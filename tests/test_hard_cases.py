"""The cases that only show up in real use: slow models, a crowd at a reopened track, Redis going away, JSON mode."""
import asyncio
import json
import time

import fakeredis
import httpx
import pytest
from conftest import ASK, TOOLS, YAML, Stream, completion, sse

from pointsman import config as C
from pointsman.app import Gateway, create_app
from pointsman.failures import Failure
from pointsman.limits import RedisStore, SafeStore
from pointsman.signals import Signals

LONG = "The monsoon reaches Kerala in the first week of June every year."
RACE = YAML.replace("smart: [one/big, two/big]", "smart: {targets: [one/big, two/big], race_after: 0.2}")


def ask(client, **more):
    return client.post("/v1/chat/completions", json={**ASK, **more})


# ------------------------------------------------------------------ racing a slow model
def test_a_slow_model_gets_company(start, world):
    world.one, world.two = [1.5], [completion("quick")]
    c = start(RACE)
    since = time.monotonic()
    r = ask(c)
    assert r.json()["choices"][0]["message"]["content"] == "quick" and time.monotonic() - since < 1
    call = c.gw.register.recent[0]
    assert [a["result"] for a in call.attempts] == ["outrun", "ok"] and call.saved
    assert c.gw.signals.of("one/big").color(c.gw.signals.clock()) == "amber" and c.gw.signals.of("one/big").failed == 0
    ask(c)
    assert world.order == ["one", "two", "two"]


def test_a_quick_model_runs_alone(start, world):
    world.one = [completion("hi")]
    ask(start(RACE))
    assert world.order == ["one"]


def test_the_slow_one_may_still_win(start, world):
    world.one, world.two = [0.4], [(503, "x")]
    r = ask(start(RACE))
    assert r.json()["choices"][0]["message"]["content"] == "late" and world.order == ["one", "two"]


def test_streams_race_and_the_loser_is_closed(start, world):
    slow = Stream([": wait\n\n"] * 40, pause=0.05)
    world.one, world.two = [slow], [sse(LONG)]
    with start(RACE).stream("POST", "/v1/chat/completions", json={**ASK, "stream": True}) as r:
        assert LONG in "".join(r.iter_lines()) and r.headers["x-pointsman-target"] == "two/big"
    assert slow.closed


# ------------------------------------------------------------------ a crowd at a reopened track
def test_only_one_call_tests_a_track_that_was_closed():
    now = [0.0]
    signals = Signals(clock=lambda: now[0])
    route = C.parse(YAML % "x.db").routes["smart"]
    one = route.targets[0]
    for _ in range(3):
        signals.bad(one, Failure("timeout", "silent"))
    assert signals.of(one).color(0) == "red"
    now[0] = 40  # open again, but nobody knows yet if it works
    firsts = [signals.order(route)[0].id for _ in range(5)]
    assert firsts == ["one/big", "two/big", "two/big", "two/big", "two/big"]
    signals.good(one, 0.5)
    assert [signals.order(route)[0].id for _ in range(2)] == ["one/big", "one/big"]


# ------------------------------------------------------------------ JSON mode and argument schemas
CITY = {"type": "json_schema", "json_schema": {"name": "city", "schema": {
    "type": "object", "required": ["city", "people"], "properties": {"people": {"type": "integer"}}}}}


@pytest.mark.parametrize("form, bad, problem", [
    ({"type": "json_object"}, "Sure! Here is the JSON:", "not valid JSON"),
    ({"type": "json_object"}, '{"city": "Ko', "not valid JSON"),
    (CITY, '{"city": "Kochi"}', "people is missing at the top level"),
    (CITY, '{"city": "Kochi", "people": "many"}', "wrong type at people")])
@pytest.mark.parametrize("stream", [False, True])
def test_json_mode_really_gives_json(start, world, form, bad, problem, stream):
    good = '{"city": "Kochi", "people": 677381}'
    world.one, world.two = ([sse(bad)], [sse(good[:9], good[9:])]) if stream else ([completion(bad)], [completion(good)])
    c = start()
    r = ask(c, response_format=form, stream=stream)
    assert "677381" in r.text and problem in c.gw.register.recent[0].attempts[0]["detail"]


def test_tool_arguments_must_fit_their_schema(start, world):
    tool = json.loads(json.dumps(TOOLS))
    tool[0]["function"]["parameters"] = {"type": "object", "required": ["city"], "properties": {"city": {"type": "string"}}}
    world.one, world.two = [completion(calls=[("weather", "{}")])], [completion(calls=[("weather", '{"city": "Kochi"}')])]
    c = start()
    assert "Kochi" in ask(c, tools=tool).text
    assert "city is missing" in c.gw.register.recent[0].attempts[0]["detail"]


def test_a_strange_schema_rejects_nothing(start, world):
    world.one = [completion('{"a": 1}')]
    r = ask(start(), response_format={"type": "json_schema", "json_schema": {"schema": {"$ref": "#/nowhere", "type": 7}}})
    assert r.headers["x-pointsman-attempts"] == "1"


# ------------------------------------------------------------------ Redis
class Broken:
    def __getattr__(self, name):
        raise ConnectionError("Redis is away")


def test_calls_go_on_when_redis_is_away(start, world):
    world.one = [completion("hi")]
    store = SafeStore(RedisStore(fakeredis.FakeAsyncRedis()), pause=60)
    store.shared = Broken()
    c = start(YAML + "\nteams: {bot: {key: pm-bot, requests_per_minute: 2, daily_budget_usd: 1}}", store=store)
    codes = [c.post("/v1/chat/completions", json=ASK, headers={"authorization": "Bearer pm-bot"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]  # still counted, in this process
    assert store.away and c.get("/api/state").status_code == 200


def test_gateways_tell_each_other_what_closed(world, tmp_path):
    server = fakeredis.FakeServer()

    async def run():
        a, b = (Gateway(C.parse(YAML % (tmp_path / f"{n}.db").as_posix()), transport=httpx.MockTransport(world),
                        store=RedisStore(fakeredis.FakeAsyncRedis(server=server))) for n in "ab")
        a.signals.bad(a.config.targets[0], Failure("quota", "daily quota used up", closed_for=600))
        jobs = [asyncio.create_task(a.share_signals())]
        await asyncio.sleep(0.1)
        jobs.append(asyncio.create_task(b.share_signals()))
        await asyncio.sleep(0.1)
        s = b.signals.of("one/big")
        found = s.color(b.signals.clock()), s.reason, b.signals.opens_in(b.config.routes["smart"])
        for j in jobs:
            j.cancel()
        await a.close()
        await b.close()
        return found
    color, reason, opens = asyncio.run(run())
    assert color == "red" and "quota" in reason and opens == 0  # the other track is open


# ------------------------------------------------------------------ apps that hang up
@pytest.mark.parametrize("when", ["before the first byte", "in the middle"])
def test_an_app_that_hangs_up_leaves_nothing_behind(world, tmp_path, when):
    source = Stream([f'data: {json.dumps({"choices": [{"index": 0, "delta": {"content": LONG}, "finish_reason": None}]})}\n\n'] * 50, pause=0.02)
    world.one = [source]

    async def run():
        text = YAML.replace("one/big, two/big", "{use: one/big, output_price: 100}, two/big") % (tmp_path / "h.db").as_posix()
        gw = Gateway(C.parse(text + "\nteams: {bot: {key: pm-bot, daily_budget_usd: 1}}"), transport=httpx.MockTransport(world))
        app, body, sent = create_app(gw), json.dumps({**ASK, "stream": True}).encode(), []
        inbox = [{"type": "http.request", "body": body, "more_body": False}]

        async def receive():
            if inbox:
                return inbox.pop()
            await asyncio.sleep(0.2 if when == "in the middle" else 0)
            return {"type": "http.disconnect"}

        async def send(m):
            if when == "before the first byte" and m["type"] == "http.response.start":
                raise OSError("the app is gone")
            sent.append(m)
        scope = {"type": "http", "method": "POST", "path": "/v1/chat/completions", "raw_path": b"", "query_string": b"", "http_version": "1.1",
                 "headers": [(b"authorization", b"Bearer pm-bot")], "client": ("127.0.0.1", 1), "server": ("x", 1), "scheme": "http", "asgi": {"version": "3.0"}}
        try:
            await app(scope, receive, send)
        except BaseException:  # noqa: BLE001 - Starlette may pass the hang-up on
            pass
        await asyncio.sleep(0.1)
        spent = (await gw.limits.spent(gw.config.teams[0]))[0]["spent"]
        call = gw.register.recent[0]
        await gw.close()
        return call.status, spent
    status, spent = asyncio.run(run())
    assert status == 499 and source.closed
    assert spent == 0 if when == "before the first byte" else 0 < spent < 0.05  # only what was really sent
