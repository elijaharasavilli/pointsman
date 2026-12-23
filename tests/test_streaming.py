"""Streams: switch before the first words, be honest after them."""
import json

import pytest
from conftest import ASK, TOOLS, YAML, Stream, completion, sse

LONG = "The monsoon reaches Kerala in the first week of June every year."


def events(client, **more):
    with client.stream("POST", "/v1/chat/completions", json={**ASK, "stream": True, **more}) as r:
        return r, [line[6:] for line in r.iter_lines() if line.startswith("data: ")]


def text(evs):
    return "".join((json.loads(e)["choices"] or [{"delta": {}}])[0]["delta"].get("content") or "" for e in evs if e != "[DONE]")


def test_a_healthy_stream_passes_unchanged(start, world):
    world.one = [sse(LONG, " Yes.")]
    c = start()
    r, evs = events(c)
    assert text(evs) == LONG + " Yes." and evs[-1] == "[DONE]" and r.headers["x-pointsman-target"] == "one/big"
    assert not any("usage" in e for e in evs)  # we asked for the counts, the app did not
    call = c.gw.register.recent[0]
    assert (call.status, call.tokens_in, call.tokens_out) == (200, 100, 50)
    _, evs = events(c, stream_options={"include_usage": True})
    assert json.loads(evs[-2])["usage"]["total_tokens"] == 150


@pytest.mark.parametrize("bad", [
    sse("The mon", cut=True), sse(cut=True), sse(), sse(" "), (503, {"error": {"message": "busy"}}), 30,
    Stream(['data: {"error": {"message": "overloaded"}}\n\n']), Stream(["data: {broken\n\n"]),
    Stream([": wait\n\n", "data: [DONE]\n\n"], pause=5),
    Stream(['data: {"choices": [{"index": 0, "delta": {"role": "assistant"}}]}\n\n'] * 50, pause=0.05)])  # alive, but says nothing
def test_a_bad_start_is_switched_silently(start, world, bad):
    world.one, world.two = [bad], [sse(LONG)]
    r, evs = events(start(YAML.replace("attempt_timeout: 2", "attempt_timeout: 0.4")))
    assert text(evs) == LONG and r.headers["x-pointsman-target"] == "two/big"


def test_a_break_after_the_first_words_is_reported(start, world):
    world.one, world.two = [sse(LONG, " And", cut=True)], [sse("other")]
    c = start()
    _, evs = events(c)
    assert text(evs[:-1]) == LONG + " And"
    assert json.loads(evs[-1])["error"]["code"] == "stream_broken" and "[DONE]" not in evs
    assert world.order == ["one"] and c.gw.register.recent[0].status == 502


def call_part(**fn):
    return {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": fn}]}


def test_streamed_tool_calls_are_checked_whole(start, world):
    world.one = [sse(call_part(name="weather", arguments=""), call_part(arguments='{"city": "K'), finish="tool_calls")]
    world.two = [sse(call_part(name="weather", arguments=""), call_part(arguments='{"city": "Kochi"}'), finish="tool_calls")]
    c = start()
    _, evs = events(c, tools=TOOLS)
    parts = [json.loads(e)["choices"][0]["delta"].get("tool_calls") for e in evs if e != "[DONE]" and json.loads(e)["choices"]]
    assert "".join(p[0]["function"]["arguments"] for p in parts if p) == '{"city": "Kochi"}'
    assert c.gw.register.recent[0].saved


def test_the_failed_stream_is_closed(start, world):
    bad = sse("The mon", cut=True)
    world.one, world.two = [bad], [sse(LONG)]
    events(start())
    assert bad.closed


def test_no_model_for_a_stream_is_a_normal_error(start, world):
    world.one = world.two = [(503, "x")]
    c = start()
    r = c.post("/v1/chat/completions", json={**ASK, "stream": True})
    assert r.status_code == 503 and r.json()["error"]["code"] == "no_model_available"


# ------------------------------------------------------------------ Claude
def test_claude_request_and_reply_are_translated(start, world):
    world.claude = [{"id": "m1", "model": "opus", "stop_reason": "tool_use", "usage": {"input_tokens": 10, "output_tokens": 4},
                     "content": [{"type": "text", "text": "Let me look."},
                                 {"type": "tool_use", "id": "t1", "name": "weather", "input": {"city": "Kochi"}}]}]
    c = start()
    history = [{"role": "system", "content": "Be short."}, {"role": "user", "content": "Weather?"},
               {"role": "assistant", "content": None, "tool_calls": [
                   {"id": "t0", "type": "function", "function": {"name": "weather", "arguments": '{"city": "Goa"}'}}]},
               {"role": "tool", "tool_call_id": "t0", "content": "29 C"}, {"role": "user", "content": "And Kochi?"}]
    r = c.post("/v1/chat/completions", json={"model": "claude", "messages": history, "tools": TOOLS, "temperature": 1.5,
                                             "tool_choice": "required", "stop": "END"}).json()
    msg = r["choices"][0]["message"]
    assert msg["content"] == "Let me look." and json.loads(msg["tool_calls"][0]["function"]["arguments"]) == {"city": "Kochi"}
    assert r["choices"][0]["finish_reason"] == "tool_calls" and r["usage"]["total_tokens"] == 14
    _, sent, headers, path = world.seen[0]
    assert path == "/v1/messages" and headers["x-api-key"] == "k3" and "authorization" not in headers
    assert sent["system"] == "Be short." and sent["temperature"] == 1.0 and sent["max_tokens"] > 0
    assert [m["role"] for m in sent["messages"]] == ["user", "assistant", "user"]
    assert [b["type"] for b in sent["messages"][2]["content"]] == ["tool_result", "text"]
    assert sent["tool_choice"] == {"type": "any"} and sent["stop_sequences"] == ["END"]


def test_claude_streams_are_translated(start, world):
    evs = [{"type": "message_start", "message": {"id": "m", "model": "opus", "usage": {"input_tokens": 7}}},
           {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
           {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hm"}},
           {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
           {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": LONG}},
           {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 9}},
           {"type": "message_stop"}]
    world.claude = [Stream([f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in evs])]
    c = start()
    _, out = events(c, model="claude")
    assert text(out) == LONG and out[-1] == "[DONE]"
    assert (c.gw.register.recent[0].tokens_in, c.gw.register.recent[0].tokens_out) == (7, 9)


def test_from_claude_to_an_openai_model(start, world):
    world.claude, world.two = [(529, {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})], [completion("ok")]
    r = start().post("/v1/chat/completions", json={**ASK, "model": "claude"})
    assert r.json()["choices"][0]["message"]["content"] == "ok"
