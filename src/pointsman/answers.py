"""Is a 200 reply really an answer? Blank replies and broken tool calls are failures too."""

from __future__ import annotations

import json
from typing import Any

import jsonschema

from .failures import Failure

FINAL = ("content_filter", "length", "refusal")  # the model stopped on purpose: another try would not be honest


def offered_tools(request: dict[str, Any]) -> set[str]:
    return {str((t.get("function") or {}).get("name")) for t in request.get("tools") or [] if isinstance(t, dict)}


def check(answer: Any, request: dict[str, Any]) -> None:
    """Raise Failure when an app could not use this chat completion."""
    choices = answer.get("choices") if isinstance(answer, dict) else None
    if not choices:
        raise Failure("bad_answer", "the reply has no choices")
    for choice in choices:
        msg = choice.get("message") or {}
        if choice.get("finish_reason") in FINAL or msg.get("refusal"):
            continue
        calls = msg.get("tool_calls") or []
        if not calls and not _has_content(msg) and not msg.get("function_call"):
            raise Failure("bad_answer", "the reply is blank")
        if not calls and wants_json(request):
            _check_json(msg.get("content"), request)
        check_calls(calls, request)


def wants_json(request: dict[str, Any]) -> bool:
    form = request.get("response_format")
    return isinstance(form, dict) and form.get("type") in ("json_object", "json_schema")


def _check_json(text: Any, request: dict[str, Any]) -> None:
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        raise Failure("bad_answer", "the app asked for JSON, the reply is not valid JSON") from None
    schema = (request["response_format"].get("json_schema") or {}).get("schema")
    if problem := _misfit(value, schema):
        raise Failure("bad_answer", f"the JSON does not fit the schema: {problem}")


def _misfit(value: Any, schema: Any) -> str:
    """Where a value breaks its schema, without repeating the value itself. A schema we can't read rejects nothing."""
    if not isinstance(schema, dict):
        return ""
    try:
        error = jsonschema.exceptions.best_match(jsonschema.Draft202012Validator(schema).iter_errors(value))
    except Exception:  # noqa: BLE001 - unknown $ref, bad pattern...: the app's schema is not the model's mistake
        return ""
    if error is None:
        return ""
    where = ".".join(str(p) for p in error.absolute_path) or "the top level"
    if error.validator == "required":
        missing = [k for k in error.validator_value if k not in error.instance]
        return f"{', '.join(missing)} is missing at {where}"
    return f"wrong {error.validator} at {where}"


def _has_content(msg: dict[str, Any]) -> bool:
    content = msg.get("content")
    return bool(content.strip()) if isinstance(content, str) else bool(content or msg.get("audio"))


def check_calls(calls: list[dict[str, Any]], request: dict[str, Any]) -> None:
    offered = offered_tools(request)
    schemas = {str((t.get("function") or {}).get("name")): (t.get("function") or {}).get("parameters")
               for t in request.get("tools") or [] if isinstance(t, dict)}
    for call in calls:
        fn = call.get("function") or {}
        name, raw = str(fn.get("name") or ""), fn.get("arguments")
        if call.get("type", "function") != "function":
            continue
        if offered and name not in offered:
            raise Failure("bad_answer", f"the model called a tool that was not offered: {name or '(no name)'}")
        try:
            args = json.loads(raw or "{}")
        except (TypeError, ValueError):
            raise Failure("bad_answer", f"the arguments of {name} are not valid JSON") from None
        if not isinstance(args, dict):
            raise Failure("bad_answer", f"the arguments of {name} are not an object")
        if problem := _misfit(args, schemas.get(name)):
            raise Failure("bad_answer", f"the arguments of {name} do not fit: {problem}")


def estimate_tokens(request: dict[str, Any]) -> int:
    """A rough size before the call (4 characters a token), to reserve room in the limits."""
    text = json.dumps(request.get("messages") or request.get("input") or "", ensure_ascii=False)
    return len(text) // 4 + 1


def usage_of(answer: dict[str, Any], request: dict[str, Any]) -> tuple[int, int]:
    """(tokens in, tokens out): what the provider reports, else an estimate."""
    u = answer.get("usage") or {}
    if u.get("prompt_tokens") is not None:
        return int(u["prompt_tokens"]), int(u.get("completion_tokens") or 0)
    said = "".join(str((c.get("message") or {}).get("content") or "") + json.dumps((c.get("message") or {}).get(
        "tool_calls") or "") for c in answer.get("choices") or [])
    return estimate_tokens(request), len(said) // 4
