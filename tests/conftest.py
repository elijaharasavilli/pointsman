"""A fake internet: each provider is a list of scripted replies, so every failure can be played exactly."""
import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from pointsman import config as C
from pointsman.app import Gateway, create_app
from pointsman.telemetry import Tracer

YAML = """
providers:
  one: {base_url: https://one.test/v1, api_key: k1}
  two: {base_url: https://two.test/v1, api_key: k2}
  claude: {kind: anthropic, base_url: https://claude.test/v1, api_key: k3}
routes:
  smart: [one/big, two/big]
  fast: {strategy: fastest, targets: [one/small, two/small]}
  claude: [claude/opus, two/big]
  vectors: {kind: embeddings, targets: [one/embed, two/embed]}
settings: {database: %s, max_wait: 0, attempt_timeout: 2, idle_timeout: 1}
"""


def completion(text=None, calls=None, finish="stop", usage=True):
    msg = {"role": "assistant", "content": text}
    if calls:
        msg["tool_calls"] = [{"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": a}} for i, (n, a) in enumerate(calls)]
        finish = "tool_calls"
    out = {"id": "x", "object": "chat.completion", "created": 1, "model": "m", "choices": [
        {"index": 0, "message": msg, "finish_reason": finish}]}
    return {**out, **({"usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}} if usage else {})}


def sse(*parts, finish="stop", cut=False, usage=True):
    """A stream: text parts, or dicts used as the delta."""
    base = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "m"}
    out = [{**base, "choices": [{"index": 0, "delta": p if isinstance(p, dict) else {"content": p}, "finish_reason": None}]} for p in parts]
    if not cut:
        out.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
        if usage:
            out.append({**base, "choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}})
    lines = [f"data: {json.dumps(c)}\n\n" for c in out] + ([] if cut else ["data: [DONE]\n\n"])
    return Stream(lines)


class Stream(httpx.AsyncByteStream):
    def __init__(self, lines, pause=0.0):
        self.lines, self.pause, self.closed = lines, pause, False

    async def __aiter__(self):
        for i, line in enumerate(self.lines):
            if self.pause and i:
                await asyncio.sleep(self.pause)
            yield line.encode()

    async def aclose(self):
        self.closed = True


class World:
    """world.one = [reply, reply...]; the last reply repeats. A reply is a dict, (status, body[, headers]), a Stream,
    an exception, or a number of seconds to stay silent."""

    def __init__(self):
        self.script, self.seen = {}, []

    def __setattr__(self, name, value):
        if name in ("script", "seen"):
            super().__setattr__(name, value)
        else:
            self.script[name] = list(value)

    async def __call__(self, request):
        name = request.url.host.split(".")[0]
        self.seen.append((name, json.loads(request.content), dict(request.headers), request.url.path))
        plan = self.script[name]
        reply = plan.pop(0) if len(plan) > 1 else plan[0]
        if isinstance(reply, (int, float)):
            await asyncio.sleep(reply)
            reply = completion("late")
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, Stream):
            return httpx.Response(200, stream=reply, headers={"content-type": "text/event-stream"})
        status, body, *headers = reply if isinstance(reply, tuple) else (200, reply)
        return httpx.Response(status, json=body, headers=headers[0] if headers else None)

    @property
    def order(self):
        return [s[0] for s in self.seen]


@pytest.fixture
def world():
    return World()


@pytest.fixture
def start(world, tmp_path):
    """start(yaml) gives a test client in front of the fake internet."""
    open_ = []

    def go(text=YAML, tracer=None, store=None):
        cfg = C.parse(text % str(tmp_path / "p.db").replace("\\", "/") if "%s" in text else text)
        gw = Gateway(cfg, transport=httpx.MockTransport(world), tracer=tracer or Tracer(), store=store)
        client = TestClient(create_app(gw))
        client.__enter__()
        client.gw = gw
        open_.append(client)
        return client

    yield go
    for c in open_:
        c.__exit__(None, None, None)


ASK = {"model": "smart", "messages": [{"role": "user", "content": "hi"}]}
TOOLS = [{"type": "function", "function": {"name": "weather", "parameters": {"type": "object", "properties": {}}}}]
