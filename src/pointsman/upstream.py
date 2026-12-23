"""One attempt at one track. Every way it can go wrong comes back as a Failure."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from . import anthropic
from .config import Settings, Target
from .failures import Failure, from_response


def request_body(target: Target, body: dict[str, Any], stream: bool) -> dict[str, Any]:
    if target.provider.kind == "anthropic":
        return anthropic.to_native({**body, "stream": stream}, target.model)
    out = {k: v for k, v in body.items() if k not in target.provider.drop}
    out["model"] = target.model
    if stream and target.provider.stream_usage:
        out["stream_options"] = {**(body.get("stream_options") or {}), "include_usage": True}
    return out


def headers(target: Target) -> dict[str, str]:
    key = target.provider.api_key
    if target.provider.kind == "anthropic":
        return {"x-api-key": key, "anthropic-version": anthropic.VERSION}
    return {"authorization": f"Bearer {key}"} if key else {}


class Upstream:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        limits = httpx.Limits(max_connections=1000, max_keepalive_connections=100)
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(settings.attempt_timeout, connect=5.0), limits=limits,
                                      transport=transport)

    async def close(self) -> None:
        await self.http.aclose()

    async def post(self, target: Target, path: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        """One call without streaming; the parsed JSON reply."""
        try:
            r = await asyncio.wait_for(self.http.post(target.provider.base_url + path, json=payload,
                                                      headers=headers(target)), timeout)
        except (asyncio.TimeoutError, httpx.TimeoutException):  # noqa: UP041 - two different classes on Python 3.10
            raise Failure("timeout", f"no answer in {timeout:g} s", 504) from None
        except httpx.HTTPError as e:
            raise Failure("network", f"{type(e).__name__}: {e}"[:200]) from None
        if r.status_code >= 400:
            raise from_response(r.status_code, r.headers, r.text)
        try:
            return r.json()
        except ValueError:
            raise Failure("bad_answer", "the reply is not JSON") from None

    async def chat(self, target: Target, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        path = "/messages" if target.provider.kind == "anthropic" else "/chat/completions"
        reply = await self.post(target, path, request_body(target, body, False), timeout)
        return anthropic.from_native(reply) if target.provider.kind == "anthropic" else reply

    async def embeddings(self, target: Target, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        reply = await self.post(target, "/embeddings", {**body, "model": target.model}, timeout)
        if not isinstance(reply, dict) or not reply.get("data"):
            raise Failure("bad_answer", "the reply has no vectors")
        return reply

    async def stream(self, target: Target, body: dict[str, Any], timeout: float) -> AsyncIterator[dict[str, Any]]:
        """OpenAI chunks as they arrive. Raises Failure when the stream breaks or stops without finishing."""
        path = "/messages" if target.provider.kind == "anthropic" else "/chat/completions"
        silence = self.settings.idle_timeout
        finished = False
        limits = httpx.Timeout(max(timeout, silence), connect=min(5.0, timeout))  # the router watches the first words
        try:
            async with self.http.stream("POST", target.provider.base_url + path, headers=headers(target), timeout=limits,
                                        json=request_body(target, body, True)) as r:
                if r.status_code >= 400:
                    raise from_response(r.status_code, r.headers, (await r.aread()).decode("utf-8", "replace"))
                events = _events(r, timeout, silence)
                source = anthropic.chunks(events) if target.provider.kind == "anthropic" else events
                async for chunk in source:
                    if chunk.get("error"):
                        raise from_response(503, r.headers, json.dumps(chunk))
                    finished = finished or any(c.get("finish_reason") for c in chunk.get("choices") or [])
                    yield chunk
        except httpx.TimeoutException:
            raise Failure("timeout", "the stream went silent", 504) from None
        except httpx.HTTPError as e:
            raise Failure("network", f"{type(e).__name__}: {e}"[:200]) from None
        if not finished:
            raise Failure("network", "the stream stopped in the middle of the answer")


async def _events(r: httpx.Response, first: float, silence: float) -> AsyncIterator[dict[str, Any]]:
    """The JSON of each `data:` line. The first line may take longer than the ones after it."""
    lines = r.aiter_lines().__aiter__()
    wait = first
    while True:
        try:
            line = await asyncio.wait_for(lines.__anext__(), wait)
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError:  # noqa: UP041
            raise Failure("timeout", f"nothing for {wait:g} s", 504) from None
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            return
        try:
            chunk = json.loads(data)
        except ValueError:
            raise Failure("bad_answer", "a stream event is not JSON") from None
        wait = silence
        if isinstance(chunk, dict):
            yield chunk
