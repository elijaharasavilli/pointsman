"""Claude's Messages API, translated to and from the OpenAI chat format your apps speak."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 4096
STOP = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls", "max_tokens": "length",
        "refusal": "content_filter"}


def _blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    out: list[dict[str, Any]] = []
    for part in content or []:
        if part.get("type") == "text" and part.get("text"):
            out.append({"type": "text", "text": part["text"]})
        elif part.get("type") == "image_url":
            url = (part.get("image_url") or {}).get("url") or ""
            if url.startswith("data:"):
                head, _, data = url.partition(",")
                out.append({"type": "image", "source": {"type": "base64", "data": data,
                                                        "media_type": head[5:].split(";")[0]}})
            else:
                out.append({"type": "image", "source": {"type": "url", "url": url}})
    return out


def _arguments(raw: Any) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """(system text, messages). Claude wants tool results inside a user message, and no two messages in a row
    from the same side."""
    system: list[str] = []
    out: list[dict[str, Any]] = []

    def push(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            out[-1]["content"] += blocks
        else:
            out.append({"role": role, "content": blocks})

    for m in messages:
        role = m.get("role")
        if role in ("system", "developer"):
            system += [b["text"] for b in _blocks(m.get("content")) if b["type"] == "text"]
        elif role == "tool":
            push("user", [{"type": "tool_result", "tool_use_id": m.get("tool_call_id"),
                           "content": _blocks(m.get("content"))}])
        elif role == "assistant":
            calls = [{"type": "tool_use", "id": c.get("id"), "name": (c.get("function") or {}).get("name"),
                      "input": _arguments((c.get("function") or {}).get("arguments"))}
                     for c in m.get("tool_calls") or []]
            push("assistant", _blocks(m.get("content")) + calls)
        else:
            push("user", _blocks(m.get("content")))
    return "\n\n".join(system), out


def _tool_choice(choice: Any, parallel: Any) -> dict[str, Any] | None:
    if isinstance(choice, dict):
        out: dict[str, Any] = {"type": "tool", "name": (choice.get("function") or {}).get("name")}
    else:
        out = {"type": {"required": "any", "none": "none"}.get(str(choice), "auto")}
    if parallel is False and out["type"] != "none":
        out["disable_parallel_tool_use"] = True
    return out if choice is not None or parallel is False else None


def to_native(body: dict[str, Any], model: str) -> dict[str, Any]:
    system, messages = _messages(body.get("messages") or [])
    out: dict[str, Any] = {"model": model, "messages": messages,
                           "max_tokens": body.get("max_completion_tokens") or body.get("max_tokens") or DEFAULT_MAX_TOKENS}
    if system:
        out["system"] = system
    for key in ("temperature", "top_p"):
        if body.get(key) is not None:
            out[key] = min(1.0, body[key]) if key == "temperature" else body[key]  # Claude's scale ends at 1
    if stop := body.get("stop"):
        out["stop_sequences"] = [stop] if isinstance(stop, str) else stop
    if body.get("stream"):
        out["stream"] = True
    if tools := body.get("tools"):
        out["tools"] = [{"name": t["function"]["name"], "description": t["function"].get("description") or "",
                         "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}}}
                        for t in tools if t.get("type", "function") == "function"]
        if choice := _tool_choice(body.get("tool_choice"), body.get("parallel_tool_calls")):
            out["tool_choice"] = choice
    return out


def _usage(u: dict[str, Any]) -> dict[str, int]:
    tokens_in = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    tokens_out = int(u.get("output_tokens") or 0)
    return {"prompt_tokens": tokens_in, "completion_tokens": tokens_out, "total_tokens": tokens_in + tokens_out}


def from_native(native: dict[str, Any]) -> dict[str, Any]:
    text, calls = "", []
    for b in native.get("content") or []:
        if b.get("type") == "text":
            text += b.get("text") or ""
        elif b.get("type") == "tool_use":
            calls.append({"id": b.get("id"), "type": "function",
                          "function": {"name": b.get("name"), "arguments": json.dumps(b.get("input") or {})}})
    msg: dict[str, Any] = {"role": "assistant", "content": text or None}
    if calls:
        msg["tool_calls"] = calls
    return {"id": native.get("id"), "object": "chat.completion", "created": int(time.time()), "model": native.get("model"),
            "choices": [{"index": 0, "message": msg, "finish_reason": STOP.get(str(native.get("stop_reason")), "stop")}],
            "usage": _usage(native.get("usage") or {})}


def _delta(e: dict[str, Any], tool_index: dict[int, int]) -> dict[str, Any] | None:
    d = e.get("delta") or {}
    if d.get("type") == "text_delta":
        return {"content": d.get("text") or ""}
    if d.get("type") == "input_json_delta":
        return {"tool_calls": [{"index": tool_index.get(e.get("index", 0), 0),
                                "function": {"arguments": d.get("partial_json") or ""}}]}
    return None  # thinking and signatures have no place in the OpenAI format


async def chunks(events: AsyncIterator[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
    """Claude's stream events as OpenAI chunks."""
    base: dict[str, Any] = {"object": "chat.completion.chunk", "created": int(time.time())}
    usage: dict[str, Any] = {}
    tool_index: dict[int, int] = {}

    def chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
        return {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    async for e in events:
        kind = e.get("type")
        if kind == "message_start":
            m = e.get("message") or {}
            base.update(id=m.get("id"), model=m.get("model"))
            usage.update(m.get("usage") or {})
            yield chunk({"role": "assistant", "content": ""})
        elif kind == "content_block_start" and (e.get("content_block") or {}).get("type") == "tool_use":
            b, i = e["content_block"], tool_index.setdefault(e.get("index", 0), len(tool_index))
            yield chunk({"tool_calls": [{"index": i, "id": b.get("id"), "type": "function",
                                         "function": {"name": b.get("name"), "arguments": ""}}]})
        elif kind == "content_block_delta" and (delta := _delta(e, tool_index)):
            yield chunk(delta)
        elif kind == "message_delta":
            usage.update({k: v for k, v in (e.get("usage") or {}).items() if v is not None})
            yield chunk({}, STOP.get(str((e.get("delta") or {}).get("stop_reason")), "stop"))
        elif kind == "message_stop":
            yield {**base, "choices": [], "usage": _usage(usage)}
        elif kind == "error":
            yield {"error": e.get("error") or {"message": "the stream failed"}}
