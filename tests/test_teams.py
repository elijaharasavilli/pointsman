"""Keys, rate limits and budgets, in memory and in Redis (a real one when TEST_REDIS_URL is set)."""
import asyncio
import os
from datetime import datetime, timezone

import fakeredis
import pytest
import redis
import redis.asyncio
from conftest import ASK, YAML, completion, sse

from pointsman.config import Team, hash_key
from pointsman.limits import LimitReached, Limits, MemoryStore, RedisStore

TEAMS = YAML.replace("one/big, two/big", "{use: one/big, input_price: 10, output_price: 100}") + f"""
teams:
  bot: {{key_hash: "{hash_key('pm-bot')}", models: [smart], requests_per_minute: 3}}
  lab: {{key_hash: "{hash_key('pm-lab')}", daily_budget_usd: 0.07}}
"""


def ask(client, key, **more):
    return client.post("/v1/chat/completions", json={**ASK, "max_tokens": 50, **more}, headers={"authorization": f"Bearer {key}"})


def test_keys(start, world):
    world.one = [completion("hi")]
    c = start(TEAMS)
    assert ask(c, "pm-bot").status_code == 200
    r = ask(c, "wrong")
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"
    r = ask(c, "pm-bot", model="fast")
    assert r.status_code == 404 and "Use one of: smart" in r.json()["error"]["message"]
    models = c.get("/v1/models", headers={"authorization": "Bearer pm-bot"}).json()["data"]
    assert [m["id"] for m in models] == ["smart"]


def test_requests_per_minute(start, world):
    world.one = [completion("hi")]
    c = start(TEAMS)
    codes = [ask(c, "pm-bot").status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    r = ask(c, "pm-bot")
    assert 1 <= int(r.headers["retry-after"]) <= 20 and r.json()["error"]["code"] == "requests_limit"
    assert ask(c, "pm-lab").status_code == 200  # another team is not affected


def test_budget(start, world):
    world.one = [completion("hi")]  # 100 in x $10 + 50 out x $100 per million = $0.006
    c = start(TEAMS)
    n = 0
    while ask(c, "pm-lab").status_code == 200:
        n += 1
    assert n == 11  # 11 x 0.006 = 0.066; the twelfth could cost more than what is left
    r = ask(c, "pm-lab")
    assert r.status_code == 429 and "daily budget of $0.07" in r.json()["error"]["message"]
    [lab] = [t for t in c.get("/api/state").json()["teams"] if t["name"] == "lab"]
    assert lab["budgets"] == [{"period": "day", "spent": 0.066, "budget": 0.07}]


def test_failed_calls_cost_nothing(start, world):
    world.one = [(503, "x")]
    c = start(TEAMS)
    ask(c, "pm-lab")
    assert c.get("/api/state").json()["teams"][1]["budgets"][0]["spent"] == 0


def test_streams_are_paid_too(start, world):
    world.one = [sse("a long enough answer to leave the station right away")]
    c = start(TEAMS)
    ask(c, "pm-lab", stream=True)
    assert c.get("/api/state").json()["teams"][1]["budgets"][0]["spent"] == 0.006


@pytest.fixture(params=["memory", "redis"])
def store(request):
    if request.param == "memory":
        return MemoryStore()
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        return RedisStore(fakeredis.FakeAsyncRedis())
    redis.from_url(url).flushdb()
    return RedisStore(redis.asyncio.from_url(url))


def test_many_calls_at_once_stay_under_the_limits(store):
    limits = Limits(store)
    team = Team("t", "", requests_per_minute=20, tokens_per_minute=1000, daily_budget_usd=1.0)

    async def one():
        try:
            await limits.enter(team, 100, 0.01)
            return 1
        except LimitReached as e:
            return e.what

    async def run():
        return await asyncio.gather(*(one() for _ in range(40)))
    got = asyncio.run(run())
    assert got.count(1) == 10  # 1000 tokens a minute is the tighter limit


def test_what_was_not_used_comes_back(store):
    async def run():
        limits = Limits(store)
        team = Team("t", "", tokens_per_minute=1000, daily_budget_usd=1.0)
        ticket = await limits.enter(team, 900, 0.9)
        with pytest.raises(LimitReached):
            await limits.enter(team, 10, 0.2)
        await limits.settle(ticket, 100, 0.1)
        await limits.enter(team, 800, 0.8)
        return await limits.spent(team)
    assert asyncio.run(run()) == [{"period": "day", "spent": 0.9, "budget": 1.0}]


def test_budgets_start_again_with_the_next_day_and_month():
    now = [datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc)]
    limits = Limits(MemoryStore(), now=lambda: now[0])
    team = Team("t", "", daily_budget_usd=1.0, monthly_budget_usd=5.0)

    async def run():
        await limits.enter(team, 1, 1.0)
        with pytest.raises(LimitReached) as e:
            await limits.enter(team, 1, 0.1)
        assert e.value.retry_after == 3600
        now[0] = datetime(2027, 1, 1, tzinfo=timezone.utc)
        await limits.enter(team, 1, 1.0)
        return [b["spent"] for b in await limits.spent(team)]
    assert asyncio.run(run()) == [1.0, 1.0]
