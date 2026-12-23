"""When does the gateway switch, when does it stop, and how long does a track stay closed?"""
import httpx
import pytest
from conftest import ASK, TOOLS, YAML, completion

from pointsman.failures import from_response

GOOD = completion("hello")


def ask(client, **more):
    return client.post("/v1/chat/completions", json={**ASK, **more})


@pytest.mark.parametrize("bad, kind", [
    ((429, {"error": {"message": "slow down"}}, {"retry-after": "7"}), "rate_limit"),
    ((429, {"error": {"message": "You exceeded your current quota", "code": "insufficient_quota"}}), "quota"),
    ((503, {"error": {"message": "overloaded"}}), "server"),
    ((500, "oops"), "server"),
    ((404, {"error": {"message": "model not found", "code": "model_not_found"}}), "retired"),
    ((401, {"error": {"message": "bad key"}}), "auth"),
    ((400, [{"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.", "status": "INVALID_ARGUMENT"}}]), "auth"),
    ((400, [{"error": {"code": 400, "message": "API key expired. Please renew the API key.", "status": "INVALID_ARGUMENT"}}]), "auth"),
    ((400, [{"error": {"code": 400, "message": "User location is not supported for the API use."}}]), "auth"),
    ((400, {"error": {"message": "too long", "code": "context_length_exceeded"}}), "context"),
    (httpx.ConnectError("refused"), "network"),
    (httpx.RemoteProtocolError("closed"), "network"),
    (30, "timeout"),
    ({**GOOD, "choices": []}, "bad_answer"),
    (completion(""), "bad_answer"),
    (completion("  \n"), "bad_answer"),
    ([1, 2], "bad_answer"),
])
def test_every_failure_of_the_first_track_is_saved(start, world, bad, kind):
    world.one, world.two = [bad], [GOOD]
    c = start(YAML.replace("attempt_timeout: 2", "attempt_timeout: 0.3"))
    r = ask(c)
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "hello"
    assert r.headers["x-pointsman-target"] == "two/big" and r.headers["x-pointsman-attempts"] == "2"
    assert c.gw.register.recent[0].attempts[0]["result"] == kind and c.gw.register.recent[0].saved


@pytest.mark.parametrize("call, problem", [
    (("weather", '{"city": "Ko'), "not valid JSON"), (("delete_all", "{}"), "not offered"), (("weather", "[1]"), "not an object")])
def test_broken_tool_calls_never_reach_the_app(start, world, call, problem):
    world.one, world.two = [completion(calls=[call])], [completion(calls=[("weather", '{"city": "Kochi"}')])]
    c = start()
    r = ask(c, tools=TOOLS)
    assert r.json()["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] == '{"city": "Kochi"}'
    assert problem in c.gw.register.recent[0].attempts[0]["detail"]


def test_answer_checks_can_be_turned_off(start, world):
    world.one = [completion("")]
    r = ask(start(YAML.replace("max_wait: 0", "max_wait: 0, check_answers: false")))
    assert r.headers["x-pointsman-attempts"] == "1"


def test_a_refusal_is_an_answer(start, world):
    """Asking another model until one stops refusing would be wrong."""
    world.one = [completion("", finish="content_filter")]
    r = ask(start())
    assert r.status_code == 200 and world.order == ["one"]


def test_the_apps_own_mistake_is_not_retried(start, world):
    world.one = [(400, {"error": {"message": "temperature must be below 2", "code": "bad_temperature"}})]
    r = ask(start())
    assert r.status_code == 400 and world.order == ["one"]
    assert r.json()["error"]["code"] == "bad_temperature" and r.headers["x-should-retry"] == "false"


def test_too_long_for_every_model_is_said_once(start, world):
    world.one = world.two = [(400, {"error": {"message": "maximum context length is 8192 tokens"}})]
    r = ask(start())
    assert r.status_code == 400 and r.json()["error"]["code"] == "context_length_exceeded" and len(world.seen) == 2


def test_all_tracks_down_gives_one_clear_error(start, world):
    world.one = world.two = [(503, {"error": {"message": "overloaded"}})]
    r = ask(start())
    err = r.json()["error"]
    assert r.status_code == 503 and err["code"] == "no_model_available" and 2 < len(err["attempts"]) <= 6
    assert int(r.headers["retry-after"]) >= 1 and r.headers["x-should-retry"] == "false"


def test_a_closed_track_is_skipped_until_it_opens(start, world):
    now = [100.0]
    world.one, world.two = [(429, {"error": {"message": "slow"}}, {"retry-after": "30"}), GOOD], [GOOD]
    c = start()
    c.gw.signals.clock = lambda: now[0]
    ask(c)
    assert c.gw.signals.of("one/big").color(now[0]) == "red"
    ask(c)
    now[0] += 29
    ask(c)
    assert world.order == ["one", "two", "two", "two"]
    now[0] += 40
    ask(c)
    assert world.order[-1] == "one" and c.gw.signals.of("one/big").color(now[0]) == "green"


def test_one_unlucky_call_does_not_close_a_track(start, world):
    now = [0.0]
    world.one, world.two = [(500, "x")], [GOOD]
    c = start()
    c.gw.signals.clock = lambda: now[0]
    ask(c)
    s = c.gw.signals.of("one/big")
    assert s.color(0) == "amber"  # still open, but tried last
    ask(c)
    assert world.order == ["one", "two", "two"]
    for _ in range(2):
        now[0] += 31  # amber wears off, it is tried first again and fails again
        ask(c)
    assert s.strikes == 3 and s.color(now[0]) == "red"


def test_a_short_wait_is_better_than_an_error(start, world):
    world.one = world.two = [(429, {"error": {"message": "slow"}}, {"retry-after": "0.4"}), GOOD]
    r = ask(start(YAML.replace("max_wait: 0", "max_wait: 2")))
    assert r.status_code == 200 and r.headers["x-pointsman-attempts"] == "3"


def test_fastest_route_learns(start, world):
    world.one, world.two = [GOOD], [GOOD]
    c = start()
    c.gw.signals.of("one/small").latency, c.gw.signals.of("two/small").latency = 2.0, 0.3
    ask(c, model="fast")
    assert world.order == ["two"]


def test_embeddings_switch_too(start, world):
    vec = {"object": "list", "data": [{"index": 0, "embedding": [0.1]}], "usage": {"prompt_tokens": 3, "total_tokens": 3}}
    world.one, world.two = [(503, "x")], [vec]
    r = start().post("/v1/embeddings", json={"model": "vectors", "input": "hi"})
    assert r.json()["data"][0]["embedding"] == [0.1] and world.seen[1][1]["model"] == "embed"


@pytest.mark.parametrize("raw, kind, closed", [
    ('{"error": {"message": "Rate limit reached for model on tokens per day (TPD): try again in 5m30.5s."}}', "quota", 330.5),
    ('{"error": {"message": "Rate limit reached on tokens per minute (TPM). Please try again in 850ms."}}', "rate_limit", 0.85),
    ('[{"error": {"code": 429, "message": "Quota exceeded: GenerateRequestsPerMinutePerProject", "details": [{"retryDelay": "31s"}]}}]',
     "rate_limit", 31),
    ('{"error": {"message": "insufficient_quota"}}', "quota", 1800), ("plain text", "rate_limit", 10)])
def test_reading_real_429_bodies(raw, kind, closed):
    f = from_response(429, {}, raw)
    assert (f.kind, f.closed_for) == (kind, closed)


def test_claude_without_credit_is_a_quota_problem():
    f = from_response(400, {}, '{"type":"error","error":{"type":"invalid_request_error","message":"Your credit balance is too low"}}')
    assert f.kind == "quota" and f.switch
