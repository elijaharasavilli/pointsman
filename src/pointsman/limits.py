"""Rate limits (token bucket) and budgets per team, in memory or shared through Redis."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any, Protocol

from .config import Team


class LimitReached(Exception):
    def __init__(self, what: str, message: str, retry_after: float):
        super().__init__(message)
        self.what, self.retry_after = what, retry_after


class Store(Protocol):
    async def take(self, key: str, amount: float, per_minute: float) -> float: ...
    async def give(self, key: str, amount: float, per_minute: float) -> None: ...
    async def add(self, key: str, amount: float, ttl: int) -> float: ...
    async def get(self, key: str) -> float: ...
    async def share(self, news: dict[str, tuple[float, str]]) -> dict[str, tuple[float, str]]: ...


log = logging.getLogger("pointsman")


class MemoryStore:
    """For one gateway process. All methods run without awaiting, so no lock is needed inside one event loop."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self.clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}
        self._sums: dict[str, tuple[float, float]] = {}

    def _level(self, key: str, per_minute: float) -> float:
        level, at = self._buckets.get(key, (per_minute, self.clock()))
        return min(per_minute, level + (self.clock() - at) * per_minute / 60)

    async def take(self, key: str, amount: float, per_minute: float) -> float:
        """Take from the bucket. Returns 0, or the seconds to wait (and then takes nothing)."""
        level = self._level(key, per_minute)
        need = min(amount, per_minute)  # one call bigger than the whole bucket passes when the bucket is full
        if level + 1e-9 < need:
            return (need - level) * 60 / per_minute
        self._buckets[key] = (level - amount, self.clock())
        return 0.0

    async def give(self, key: str, amount: float, per_minute: float) -> None:
        self._buckets[key] = (min(per_minute, self._level(key, per_minute) + amount), self.clock())

    async def add(self, key: str, amount: float, ttl: int) -> float:
        total = max(0.0, await self.get(key) + amount)
        self._sums[key] = (total, self.clock() + ttl)
        return total

    async def get(self, key: str) -> float:
        total, until = self._sums.get(key, (0.0, 0.0))
        if until and until < self.clock():
            self._sums.pop(key, None)
            return 0.0
        return total


    async def share(self, news: dict[str, tuple[float, str]]) -> dict[str, tuple[float, str]]:
        return {}  # nobody to tell


# Runs inside Redis, so two gateways can never take the same tokens
_TAKE = """
local t = redis.call('TIME'); local now = tonumber(t[1]) + tonumber(t[2]) / 1e6
local cap, amount = tonumber(ARGV[1]), tonumber(ARGV[2])
local b = redis.call('HMGET', KEYS[1], 'level', 'at')
local level = math.min(cap, (tonumber(b[1]) or cap) + (now - (tonumber(b[2]) or now)) * cap / 60)
local need = math.min(amount, cap)
if ARGV[3] == '1' and level + 1e-6 < need then return tostring((need - level) * 60 / cap) end
redis.call('HSET', KEYS[1], 'level', tostring(math.min(cap, level - amount)), 'at', tostring(now))
redis.call('EXPIRE', KEYS[1], 180)
return '0'
"""


class RedisStore:
    """For several gateway processes that share the same teams."""

    def __init__(self, client: Any, prefix: str = "pointsman:"):
        self.r, self.prefix = client, prefix
        self._take = client.register_script(_TAKE)

    async def take(self, key: str, amount: float, per_minute: float) -> float:
        return float(await self._take(keys=[self.prefix + key], args=[per_minute, amount, "1"]))

    async def give(self, key: str, amount: float, per_minute: float) -> None:
        await self._take(keys=[self.prefix + key], args=[per_minute, -amount, "0"])

    async def add(self, key: str, amount: float, ttl: int) -> float:
        pipe = self.r.pipeline()
        pipe.incrbyfloat(self.prefix + key, amount)
        pipe.expire(self.prefix + key, ttl)
        return float((await pipe.execute())[0])

    async def get(self, key: str) -> float:
        return float(await self.r.get(self.prefix + key) or 0)


    async def share(self, news: dict[str, tuple[float, str]]) -> dict[str, tuple[float, str]]:
        """Tell the other gateways which tracks closed here, and hear which ones they closed."""
        pipe = self.r.pipeline(transaction=False)
        for track, (seconds, reason) in news.items():
            pipe.set(f"{self.prefix}red:{track}", reason, px=max(1, int(seconds * 1000)))
        if news:
            pipe.sadd(self.prefix + "reds", *news)
            pipe.expire(self.prefix + "reds", 86400)
        pipe.smembers(self.prefix + "reds")
        tracks = [_text(t) for t in (await pipe.execute())[-1]]
        pipe = self.r.pipeline(transaction=False)
        for t in tracks:
            pipe.pttl(f"{self.prefix}red:{t}")
            pipe.get(f"{self.prefix}red:{t}")
        got = await pipe.execute() if tracks else []
        return {t: (got[2 * i] / 1000, _text(got[2 * i + 1])) for i, t in enumerate(tracks) if got[2 * i] > 0 and got[2 * i + 1]}


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


class SafeStore:
    """Redis, and this process's own memory while Redis is away. Losing the counter must not stop every app."""

    def __init__(self, shared: RedisStore, pause: float = 5.0):
        self.shared, self.own, self.pause = shared, MemoryStore(), pause
        self.away_until = 0.0

    @property
    def away(self) -> bool:
        return time.monotonic() < self.away_until

    async def _ask(self, call: Callable[[Any], Awaitable[Any]]) -> Any:
        if not self.away:
            try:
                return await asyncio.wait_for(call(self.shared), 1.5)
            except Exception as e:  # noqa: BLE001 - whatever is wrong with Redis, the calls go on
                self.away_until = time.monotonic() + self.pause
                log.warning("Redis does not answer (%s). Limits are counted in this process until it is back", type(e).__name__)
        return await call(self.own)

    async def take(self, key: str, amount: float, per_minute: float) -> float:
        return await self._ask(lambda s: s.take(key, amount, per_minute))

    async def give(self, key: str, amount: float, per_minute: float) -> None:
        await self._ask(lambda s: s.give(key, amount, per_minute))

    async def add(self, key: str, amount: float, ttl: int) -> float:
        return await self._ask(lambda s: s.add(key, amount, ttl))

    async def get(self, key: str) -> float:
        return await self._ask(lambda s: s.get(key))

    async def share(self, news: dict[str, tuple[float, str]]) -> dict[str, tuple[float, str]]:
        return await self._ask(lambda s: s.share(news))


class Ticket:
    """What one call reserved. `settle` replaces the estimate with the real numbers."""

    def __init__(self, team: Team, tokens: int, cost: float, periods: list[tuple[str, int, float]]):
        self.team, self.tokens, self.cost, self.periods = team, tokens, cost, periods


class Limits:
    def __init__(self, store: Store, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.store, self.now = store, now

    def _periods(self, team: Team) -> list[tuple[str, int, float]]:
        """(key, seconds to keep, budget) for each budget of this team. Days and months are in UTC."""
        d, out = self.now(), []
        if team.daily_budget_usd:
            out.append((f"spend:{team.name}:{d:%Y-%m-%d}", 3 * 86400, team.daily_budget_usd))
        if team.monthly_budget_usd:
            out.append((f"spend:{team.name}:{d:%Y-%m}", 63 * 86400, team.monthly_budget_usd))
        return out

    def _until_next(self, key: str) -> float:
        d = self.now()
        if key.count("-") == 2:
            return 86400 - (d.hour * 3600 + d.minute * 60 + d.second)
        first = d.replace(year=d.year + d.month // 12, month=d.month % 12 + 1, day=1, hour=0, minute=0, second=0)
        return (first - d).total_seconds()

    async def enter(self, team: Team, tokens: int, cost: float) -> Ticket:
        """Reserve room for a call, or raise LimitReached. The estimate is reserved first, so many calls at the
        same moment can't all slip under the budget together."""
        periods = self._periods(team)
        for i, (key, ttl, budget) in enumerate(periods):
            total = await self.store.add(key, cost, ttl)
            if total - cost >= budget or (cost and total > budget * 1.0000001):
                for k, t, _ in periods[:i + 1]:
                    await self.store.add(k, -cost, t)
                word = "daily" if key.count("-") == 2 else "monthly"
                raise LimitReached("budget", f"team {team.name} has used its {word} budget of ${budget:g}",
                                   self._until_next(key))
        try:
            await self._rate(team, tokens)
        except LimitReached:
            for key, ttl, _ in periods:
                await self.store.add(key, -cost, ttl)
            raise
        return Ticket(team, tokens, cost, periods)

    async def _rate(self, team: Team, tokens: int) -> None:
        if team.requests_per_minute:
            wait = await self.store.take(f"rpm:{team.name}", 1, team.requests_per_minute)
            if wait:
                raise LimitReached("requests", f"team {team.name} may send {team.requests_per_minute} requests a "
                                               "minute", wait)
        if team.tokens_per_minute:
            wait = await self.store.take(f"tpm:{team.name}", tokens, team.tokens_per_minute)
            if wait:
                if team.requests_per_minute:
                    await self.store.give(f"rpm:{team.name}", 1, team.requests_per_minute)
                raise LimitReached("tokens", f"team {team.name} may use {team.tokens_per_minute} tokens a minute", wait)

    async def settle(self, ticket: Ticket, tokens: int, cost: float) -> None:
        for key, ttl, _ in ticket.periods:
            await self.store.add(key, cost - ticket.cost, ttl)
        if ticket.team.tokens_per_minute and tokens != ticket.tokens:
            await self.store.give(f"tpm:{ticket.team.name}", ticket.tokens - tokens, ticket.team.tokens_per_minute)

    async def spent(self, team: Team) -> list[dict[str, Any]]:
        return [{"period": "day" if key.count("-") == 2 else "month", "spent": round(await self.store.get(key), 6),
                 "budget": budget} for key, _, budget in self._periods(team)]
