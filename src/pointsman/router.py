"""The switch itself: try a track, look at the answer, and move to the next track when it is no good."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any

from . import answers, rules
from .config import Route, Settings, Target
from .failures import Failure
from .signals import Signals
from .upstream import Upstream


@dataclass
class Attempt:
    target: str
    result: str  # "ok" or the kind of failure
    detail: str
    seconds: float


@dataclass
class Journey:
    """Everything that happened to one call."""

    route: str
    attempts: list[Attempt] = field(default_factory=list)
    target: Target | None = None  # the track that answered
    started: float = field(default_factory=time.monotonic)
    facts: dict[str, Any] = field(default_factory=dict)  # what the app knows, for the rules of the route
    on_attempt: Callable[[Attempt], None] | None = None

    def note(self, target: Target, result: str, detail: str, since: float) -> None:
        a = Attempt(target.id, result, detail, round(time.monotonic() - since, 3))
        self.attempts.append(a)
        if self.on_attempt:
            self.on_attempt(a)

    @property
    def seconds(self) -> float:
        return round(time.monotonic() - self.started, 3)


class NoTrack(Exception):
    """No target gave a usable answer."""

    def __init__(self, journey: Journey, last: Failure | None, opens_in: float):
        self.journey, self.last, self.opens_in = journey, last, opens_in
        tried = ", ".join(f"{a.target} ({a.result})" for a in journey.attempts) or "every model is closed right now"
        super().__init__(f"no model could answer '{journey.route}': {tried}")


Try = Callable[[Target, float], Awaitable[Any]]


class Router:
    def __init__(self, settings: Settings, signals: Signals, upstream: Upstream,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self.s, self.signals, self.up, self.sleep = settings, signals, upstream, sleep

    async def _run(self, route: Route, journey: Journey, attempt: Try) -> Any:
        """Go round the open tracks until one answers, the attempts are used up, or the time is over."""
        race = Race(self, route, journey, attempt)
        lap = 0
        while len(journey.attempts) < self.s.max_attempts:
            tracks = [t for t in self.signals.order(route) if t.id not in race.too_long]
            if not tracks and not await self._wait_for_track(route, race.too_long, race.deadline):
                break
            won, result = await race.run(tracks)
            if won:
                return result
            last = race.last
            if last and last.kind == "context" and len(race.too_long) == len(route.targets):
                raise last  # no model is big enough: the caller has to send less
            if time.monotonic() >= race.deadline - 0.05:
                break
            lap += 1
            await self.sleep(min(2.0, 0.25 * 2 ** lap, max(0.0, race.deadline - time.monotonic())))
        raise NoTrack(journey, race.last, self.signals.opens_in(route))

    async def _wait_for_track(self, route: Route, too_long: set[str], deadline: float) -> bool:
        """All tracks are red. Wait if one opens soon, so a short rate limit does not reach the app."""
        if len(too_long) == len(route.targets):
            return False
        wait = self.signals.opens_in(route)
        if wait > self.s.max_wait or time.monotonic() + wait >= deadline:
            return False
        await self.sleep(wait + 0.01)
        return True

    # ------------------------------------------------------------------ the three kinds of calls
    async def chat(self, route: Route, body: dict[str, Any], journey: Journey) -> dict[str, Any]:
        mine = rules.for_request(route.rules, body)

        async def attempt(target: Target, timeout: float) -> dict[str, Any]:
            answer = await self.up.chat(target, body, timeout)
            if self.s.check_answers:
                answers.check(answer, body)
            rules.check(answer, mine, journey.facts)
            return answer
        return await self._run(route, journey, attempt)

    async def embeddings(self, route: Route, body: dict[str, Any], journey: Journey) -> dict[str, Any]:
        return await self._run(route, journey, lambda target, timeout: self.up.embeddings(target, body, timeout))

    async def stream(self, route: Route, body: dict[str, Any], journey: Journey) -> Departure:
        """A stream whose beginning is already known to be healthy."""
        mine = rules.for_request(route.rules, body)

        async def attempt(target: Target, timeout: float) -> Departure:
            source = self.up.stream(target, body, timeout)
            d = Departure(source, body)
            try:
                await d.board(self.s.hold_chars if self.s.check_answers else 0, timeout, bool(mine))
                rules.check(d.answer(), mine, journey.facts)
            except BaseException:
                await source.aclose()
                raise
            return d
        return await self._run(route, journey, attempt)


class Race:
    """Tries tracks one after the other. With `race_after` a slow track gets company: the next one starts too,
    and the first good answer wins."""

    def __init__(self, router: Router, route: Route, journey: Journey, attempt: Try):
        self.router, self.route, self.journey, self.attempt = router, route, journey, attempt
        self.deadline = journey.started + router.s.total_timeout
        self.last: Failure | None = None
        self.too_long: set[str] = set()  # tracks whose model can't take this much text
        self.running: dict[asyncio.Task[Any], tuple[Target, float]] = {}

    def _start(self, tracks: list[Target]) -> bool:
        left = self.deadline - time.monotonic()
        used = len(self.journey.attempts) + len(self.running)
        if not tracks or left <= 0.05 or used >= self.router.s.max_attempts:
            return False
        target = tracks.pop(0)
        task = asyncio.ensure_future(self.attempt(target, min(self.router.s.attempt_timeout, left)))
        self.running[task] = (target, time.monotonic())
        return True

    async def run(self, tracks: list[Target]) -> tuple[bool, Any]:
        tracks = list(tracks)
        try:
            while self.running or self._start(tracks):
                patience = self.route.race_after if self.route.race_after and tracks and len(self.running) < 2 else None
                done, _ = await asyncio.wait(self.running, timeout=patience, return_when=asyncio.FIRST_COMPLETED)
                if not done and not self._start(tracks):
                    done, _ = await asyncio.wait(self.running, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if self._good(task):
                        return True, task.result()
            return False, None
        finally:
            await self._stop_others()

    def _good(self, task: asyncio.Task[Any]) -> bool:
        target, since = self.running.pop(task)
        signals = self.router.signals
        try:
            task.result()
        except Failure as f:
            self.last = f
            signals.bad(target, f)
            self.journey.note(target, f.kind, f.detail, since)
            if not f.switch:
                raise
            if f.kind == "context":
                self.too_long.add(target.id)
            return False
        signals.good(target, time.monotonic() - since)
        for other, (slower, began) in self.running.items():
            if not other.done():
                signals.slow(slower)
                self.journey.note(slower, "outrun", "another model answered sooner", began)
        self.journey.note(target, "ok", "", since)
        self.journey.target = target
        return True

    async def _stop_others(self) -> None:
        """End what is still under way, so it does not go on costing tokens."""
        rest, self.running = list(self.running), {}
        for task in rest:
            task.cancel()
        for result in await asyncio.gather(*rest, return_exceptions=True):
            if isinstance(result, Departure):  # finished in the same moment as the winner
                await result.close()


class Departure:
    """Holds the first chunks back until there is real text, or a complete and valid tool call.

    Before that moment another track can still take over without the app noticing. After it, the app has
    already shown the words, so a break is reported as an error instead of being hidden.
    """

    def __init__(self, source: AsyncIterator[dict[str, Any]], request: dict[str, Any]):
        self.source, self.request = source, request
        self.held: list[dict[str, Any]] = []
        self.text = ""
        self.calls: dict[int, dict[str, Any]] = {}
        self.finish: str | None = None
        self.usage: dict[str, Any] | None = None
        self.alive = False  # has the model begun to say, call or think anything?

    async def close(self) -> None:
        await self.source.aclose()  # type: ignore[attr-defined]

    def _read(self, chunk: dict[str, Any]) -> None:
        self.usage = chunk.get("usage") or self.usage
        for c in chunk.get("choices") or []:
            delta = c.get("delta") or {}
            self.alive = self.alive or any(v for k, v in delta.items() if k != "role")
            self.text += delta.get("content") or delta.get("refusal") or ""
            for tc in delta.get("tool_calls") or []:
                slot = self.calls.setdefault(tc.get("index", 0), {"type": "function",
                                                                  "function": {"name": "", "arguments": ""}})
                fn = tc.get("function") or {}
                slot["id"] = tc.get("id") or slot.get("id")
                slot["function"]["name"] += fn.get("name") or ""
                slot["function"]["arguments"] += fn.get("arguments") or ""
            self.finish = c.get("finish_reason") or self.finish

    async def _next(self, latest: float, timeout: float) -> dict[str, Any] | None:
        """The next chunk, or None at the end. Empty chunks do not buy a silent model more time."""
        wait = None if self.alive else max(0.0, latest - time.monotonic())
        try:
            return await asyncio.wait_for(anext(self.source, None), wait)
        except asyncio.TimeoutError:  # noqa: UP041
            raise Failure("timeout", f"nothing said in {timeout:g} s", 504) from None

    async def board(self, hold: int, timeout: float, ruled: bool = False) -> None:
        """`ruled`: a rule needs the complete tool call, so nothing leaves before the end."""
        latest, whole = time.monotonic() + timeout, ruled or answers.wants_json(self.request)
        while (chunk := await self._next(latest, timeout)) is not None:
            self.held.append(chunk)
            self._read(chunk)
            if (hold == 0 and not ruled) or (0 < hold <= len(self.text) and not self.calls and not whole):
                return
        if hold:
            answers.check(self.answer(), self.request)  # short answers, tool calls and JSON are checked whole

    def answer(self) -> dict[str, Any]:
        """What was said so far, as one complete reply."""
        msg: dict[str, Any] = {"role": "assistant", "content": self.text or None}
        if self.calls:
            msg["tool_calls"] = [self.calls[i] for i in sorted(self.calls)]
        choices = [{"index": 0, "message": msg, "finish_reason": self.finish}] if self.finish or self.text or self.calls else []
        return {"choices": choices, **({"usage": self.usage} if self.usage else {})}

    async def chunks(self) -> AsyncIterator[dict[str, Any]]:
        for chunk in self.held:
            yield chunk
        async with aclosing(self.source) as rest:  # type: ignore[type-var]
            async for chunk in rest:
                self._read(chunk)
                yield chunk
