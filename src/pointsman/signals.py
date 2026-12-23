"""One signal per track: green (open), amber (failed lately, tried last) or red (closed for a known time)."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from .config import Route, Target
from .failures import Failure

STRIKES = 3  # this many failures in a row close a track
FIRST_CLOSE, LONGEST_CLOSE = 5.0, 120.0
AMBER_FOR = 30.0


@dataclass
class Signal:
    target: str
    red_until: float = 0.0
    reason: str = ""
    strikes: int = 0  # failures in a row
    last_failure: float = -1e9
    latency: float | None = None  # seconds, moving average of good answers
    answered: int = 0
    failed: int = 0
    probe_until: float = 0.0  # one call is finding out whether this track works again

    def color(self, now: float) -> str:
        if now < self.red_until:
            return "red"
        # A track that was closed stays amber until a call has really come through
        return "amber" if self.strikes >= STRIKES or self.strikes and now - self.last_failure < AMBER_FOR else "green"


class Signals:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._all: dict[str, Signal] = {}
        self.news: dict[str, tuple[float, str]] = {}  # tracks closed here, not yet told to the other gateways

    def of(self, target: Target | str) -> Signal:
        key = target if isinstance(target, str) else target.id
        return self._all.setdefault(key, Signal(key))

    def good(self, target: Target, seconds: float) -> None:
        s = self.of(target)
        s.strikes, s.red_until, s.reason, s.probe_until = 0, 0.0, "", 0.0
        s.answered += 1
        s.latency = seconds if s.latency is None else s.latency * 0.7 + seconds * 0.3

    def bad(self, target: Target, f: Failure) -> None:
        """Known waiting times close the track at once. Others need three failures in a row, then twice as long
        each time, so one unlucky call does not close a healthy track."""
        if f.kind in ("bad_request", "context"):  # the request's fault, not the track's
            return
        s, now = self.of(target), self.clock()
        s.strikes, s.failed, s.last_failure, s.probe_until = s.strikes + 1, s.failed + 1, now, 0.0
        closed = f.closed_for
        if not closed and f.kind != "bad_answer" and s.strikes >= STRIKES:
            closed = min(LONGEST_CLOSE, FIRST_CLOSE * 2 ** (s.strikes - STRIKES))
        if closed:
            s.red_until, s.reason = max(s.red_until, now + closed), str(f)
            self.news[target.id] = (closed, s.reason)

    def slow(self, target: Target) -> None:
        """Another track answered sooner. Not a failure, but for a while this one is tried last."""
        s = self.of(target)
        s.strikes, s.last_failure, s.probe_until = max(1, s.strikes), self.clock(), 0.0

    def heard(self, target: str, seconds: float, reason: str) -> None:
        """Another gateway closed this track: believe it, so not every gateway has to run into the same wall."""
        s, until = self.of(target), self.clock() + seconds
        if until > s.red_until + 1:
            s.red_until, s.reason, s.strikes, s.last_failure = until, reason, max(1, s.strikes), self.clock()

    def _probe(self, s: Signal, now: float) -> bool:
        """After a closure exactly one call at a time goes first and tests the track. The others stay on safe tracks."""
        if s.strikes < STRIKES or now < s.probe_until:
            return False
        s.probe_until = now + AMBER_FOR
        return True

    def order(self, route: Route) -> list[Target]:
        """Open tracks in the order to try them: green before amber, then the route's own order or the fastest."""
        now = self.clock()
        open_ = [(i, t, self.of(t)) for i, t in enumerate(route.targets) if self.of(t).color(now) != "red"]

        def rank(item: tuple[int, Target, Signal]) -> tuple[bool, float, int]:
            i, _, s = item
            fast = (s.latency or 0.0) if route.strategy == "fastest" else 0.0  # untried tracks count as fast
            return s.color(now) == "amber" and not self._probe(s, now), fast, i
        return [t for _, t, _ in sorted(open_, key=rank)]

    def opens_in(self, route: Route) -> float:
        """Seconds until the first track of this route opens again."""
        now = self.clock()
        return max(0.0, min(self.of(t).red_until for t in route.targets) - now)
