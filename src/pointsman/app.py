"""The HTTP side: the same addresses as the OpenAI API, plus the board, the metrics and the health check."""

from __future__ import annotations

import asyncio
import hmac
import json
import math
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, answers, rules
from .config import Config, Route, Team, hash_key
from .failures import Failure
from .limits import LimitReached, Limits, MemoryStore, RedisStore, SafeStore, Ticket
from .register import Call, Register
from .router import Attempt, Departure, Journey, NoTrack, Router
from .signals import Signals
from .telemetry import Metrics, Tracer
from .upstream import Upstream

STATIC = Path(__file__).parent / "static"
LOCAL = {"127.0.0.1", "::1", "[::1]", "localhost", "testclient", "testserver"}
OPEN_TEAM = Team("local", "")  # used when the file has no teams: only this computer may call


def is_local(request: Request) -> bool:
    """Really from this computer? Not when a proxy passed it on, and not when a web page in the browser sent it."""
    def host(value: str) -> str:
        return value.rsplit(":", 1)[0] if value.count(":") == 1 or value.startswith("[") and "]:" in value else value
    origin = request.headers.get("origin", "").partition("://")[2]
    return ((request.client.host if request.client else "") in LOCAL and "x-forwarded-for" not in request.headers
            and host(request.headers.get("host", "")) in LOCAL and (not origin or host(origin) in LOCAL))


class ApiError(Exception):
    """An error in the OpenAI format, so every SDK shows it properly."""

    def __init__(self, status: int, code: str, message: str, retry_after: float | None = None, attempts: list[Any] | None = None):
        self.status, self.code, self.message = status, code, message
        self.retry_after, self.attempts = retry_after, attempts

    def body(self) -> dict[str, Any]:
        err = {"message": self.message, "type": "pointsman_error", "code": self.code, "param": None}
        return {"error": {**err, **({"attempts": self.attempts} if self.attempts is not None else {})}}

    def headers(self) -> dict[str, str]:
        # The gateway has tried everything already, so the SDK must not start its own round of retries
        h = {"x-should-retry": "false"}
        if self.retry_after is not None:
            h["retry-after"] = str(max(1, math.ceil(self.retry_after)))
        return h


class Gateway:
    """Everything one running gateway holds."""

    def __init__(self, config: Config, transport: httpx.AsyncBaseTransport | None = None, store: Any = None,
                 tracer: Tracer | None = None):
        self.config = config
        s = config.settings
        self.signals = Signals()
        self.upstream = Upstream(s, transport)
        self.router = Router(s, self.signals, self.upstream)
        self.limits = Limits(store or _store(s.redis_url))
        self.register = Register(s.database)
        self.metrics, self.tracer = Metrics(), tracer or Tracer()
        self.public_board = False  # only for the public demo, which has nothing to hide
        self.totals: tuple[float, dict[str, Any]] = (0.0, {})
        self.listeners: set[asyncio.Queue[dict[str, Any]]] = set()

    async def share_signals(self) -> None:
        """Once a second: tell the other gateways what closed here, and hear what closed there."""
        while True:
            news, self.signals.news = self.signals.news, {}
            for track, (seconds, reason) in (await self.limits.store.share(news)).items():
                self.signals.heard(track, seconds, reason)
            await asyncio.sleep(1)

    async def close(self) -> None:
        await self.upstream.close()
        self.register.close()

    # ------------------------------------------------------------------ who is calling
    def team_of(self, request: Request) -> Team:
        if not self.config.teams:
            if is_local(request):
                return OPEN_TEAM
            raise ApiError(401, "no_teams", "this gateway has no teams yet, so it only answers its own computer. "
                                            "Add one with: pointsman key TEAM")
        given = request.headers.get("authorization", "").removeprefix("Bearer ").strip() or request.headers.get("x-api-key", "")
        digest = hash_key(given)
        for team in self.config.teams:
            if hmac.compare_digest(team.key_hash, digest):
                return team
        raise ApiError(401, "invalid_api_key", "this key does not belong to any team of this gateway")

    def route_for(self, team: Team, name: Any, kind: str) -> Route:
        route = self.config.routes.get(str(name))
        if route is None or route.kind != kind or (team.models and route.name not in team.models):
            allowed = [r.name for r in self.config.routes.values() if r.kind == kind and (not team.models or r.name in team.models)]
            raise ApiError(404, "model_not_found", f"there is no model '{name}' for team {team.name}. "
                                                   f"Use one of: {', '.join(allowed) or '(none)'}")
        return route

    # ------------------------------------------------------------------ one call, from ticket to register
    async def enter(self, team: Team, route: Route, body: dict[str, Any]) -> Ticket:
        tokens_in = answers.estimate_tokens(body)
        room = int(body.get("max_completion_tokens") or body.get("max_tokens") or (500 if route.kind == "chat" else 0))
        cost = max(t.cost(tokens_in, room) for t in route.targets)
        try:
            return await self.limits.enter(team, tokens_in + room, cost)
        except LimitReached as e:
            self.finish(Call(new_id(), team.name, route.name, status=429))
            raise ApiError(429, f"{e.what}_limit", str(e), e.retry_after) from None

    def journey(self, call: Call) -> Journey:
        def told(a: Attempt) -> None:
            self.tell({"kind": "attempt", "id": call.id, "team": call.team, "route": call.route, **asdict(a)})
        self.tell({"kind": "start", "id": call.id, "team": call.team, "route": call.route})
        return Journey(call.route, on_attempt=told)

    async def travel(self, start: Callable[..., Awaitable[Any]], route: Route, body: dict[str, Any], call: Call, journey: Journey,
                     ticket: Ticket) -> Any:
        """Send the call off. When it fails or the app hangs up, the reserved room is given back."""
        try:
            return await start(route, body, journey)
        except (NoTrack, Failure) as e:
            error = _failed(e)
            await self.settle(call, journey, ticket, None, body, error.status)
            raise error from None
        except BaseException:
            await asyncio.shield(self.settle(call, journey, ticket, None, body, 499))
            raise

    async def settle(self, call: Call, journey: Journey, ticket: Ticket, answer: dict[str, Any] | None,
                     body: dict[str, Any], status: int) -> None:
        call.status, call.seconds, call.attempts = status, journey.seconds, [asdict(a) for a in journey.attempts]
        if journey.target and answer is not None:
            call.target = journey.target.id
            call.tokens_in, call.tokens_out = answers.usage_of(answer, body)
            call.cost = journey.target.cost(call.tokens_in, call.tokens_out)
        await self.limits.settle(ticket, call.tokens_in + call.tokens_out, call.cost)
        self.finish(call)

    def finish(self, call: Call) -> None:
        self.register.add(call)
        self.metrics.record(call)
        self.tracer.record(call)
        self.tell({"kind": "done", **call.to_dict()})

    # ------------------------------------------------------------------ the board
    def tell(self, event: dict[str, Any]) -> None:
        for q in self.listeners:
            if q.qsize() < 500:  # a sleeping browser tab must not fill the memory
                q.put_nowait(event)

    async def state(self) -> dict[str, Any]:
        now = self.signals.clock()
        tracks = []
        for t in self.config.targets:
            s = self.signals.of(t)
            tracks.append({"id": t.id, "provider": t.provider.name, "model": t.model, "signal": s.color(now),
                           "opens_in": round(max(0.0, s.red_until - now), 1), "reason": s.reason if s.red_until > now else "",
                           "latency": s.latency, "answered": s.answered, "failed": s.failed})
        teams = [{"name": t.name, "requests_per_minute": t.requests_per_minute, "budgets": await self.limits.spent(t)}
                 for t in self.config.teams or [OPEN_TEAM]]
        if time.monotonic() - self.totals[0] > 1:  # many open boards ask for the same numbers
            self.totals = (time.monotonic(), await asyncio.to_thread(self.register.totals, time.time() - 86400))
        return {"version": __version__, "tracks": tracks, "teams": teams,
                "routes": [{"name": r.name, "kind": r.kind, "strategy": r.strategy, "targets": [t.id for t in r.targets]}
                           for r in self.config.routes.values()],
                "totals": self.totals[1],
                "recent": [c.to_dict() for c in list(self.register.recent)[:40]]}


def new_id() -> str:
    return secrets.token_hex(6)


def _store(redis_url: str) -> Any:
    if not redis_url:
        return MemoryStore()
    try:
        from redis.asyncio import from_url
    except ImportError:
        raise RuntimeError("redis_url needs: pip install 'pointsman[redis]'") from None
    return SafeStore(RedisStore(from_url(redis_url, socket_timeout=1, socket_connect_timeout=1)))


def _failed(e: Exception) -> ApiError:
    """The answer for the app when the call could not be saved."""
    if isinstance(e, NoTrack):
        return ApiError(503, "no_model_available", str(e), max(e.opens_in, 1.0), [asdict(a) for a in e.journey.attempts])
    assert isinstance(e, Failure)
    code = "context_length_exceeded" if e.kind == "context" else "bad_request"
    err = e.body.get("error") if isinstance(e.body, dict) else None
    if isinstance(err, dict) and err.get("code"):
        code = str(err["code"])
    return ApiError(400 if e.kind == "context" else e.status, code, e.detail)


async def _body(request: Request) -> dict[str, Any]:
    try:
        body = json.loads(await request.body())
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_json", "the request body must be a JSON object")
    return body


def _sse(data: Any) -> bytes:
    return f"data: {data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)}\n\n".encode()


def _facts(route: Route, body: dict[str, Any]) -> dict[str, Any]:
    """Take the facts for the rules out of the request, the models never see this field. A forgotten fact is the
    app's mistake: saying so is safer than quietly skipping the rule."""
    facts = body.pop("facts", None) or {}
    if not isinstance(facts, dict):
        raise ApiError(400, "invalid_request", "'facts' must be an object, like {\"demand_mw\": 910}")
    missing = rules.missing_facts(rules.for_request(route.rules, body), facts)
    if missing:
        raise ApiError(400, "missing_facts", f"the rules of '{route.name}' need these facts: {', '.join(missing)}. "
                                             f"With the OpenAI SDK: extra_body={{\"facts\": {{\"{missing[0]}\": ...}}}}")
    return facts


def create_app(gateway: Gateway) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        sharing = asyncio.create_task(gateway.share_signals())
        yield
        sharing.cancel()
        await gateway.close()

    app = FastAPI(title="Pointsman", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.gateway = gateway

    @app.exception_handler(ApiError)
    async def on_error(_: Request, e: ApiError) -> JSONResponse:
        return JSONResponse(e.body(), e.status, e.headers())

    _api(app, gateway)
    _board(app, gateway)
    return app


def _api(app: FastAPI, gw: Gateway) -> None:
    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> Response:
        team, body = gw.team_of(request), await _body(request)
        if not isinstance(body.get("messages"), list) or not body["messages"]:
            raise ApiError(400, "invalid_request", "'messages' must be a list with at least one message")
        route = gw.route_for(team, body.get("model"), "chat")
        facts = _facts(route, body)
        ticket = await gw.enter(team, route, body)
        call = Call(new_id(), team.name, route.name, stream=bool(body.get("stream")))
        journey = gw.journey(call)
        journey.facts = facts
        result = await gw.travel(gw.router.stream if call.stream else gw.router.chat, route, body, call, journey, ticket)
        if isinstance(result, Departure):
            async def never_left() -> None:
                await result.close()
                await gw.settle(call, journey, ticket, None, body, 499)
            return Train(_train(gw, result, call, journey, ticket, body), never_left, {**_headers(call, journey), "cache-control": "no-cache"})
        await gw.settle(call, journey, ticket, result, body, 200)
        return JSONResponse(result, headers=_headers(call, journey))

    @app.post("/v1/embeddings")
    async def embeddings(request: Request) -> Response:
        team, body = gw.team_of(request), await _body(request)
        route = gw.route_for(team, body.get("model"), "embeddings")
        ticket = await gw.enter(team, route, body)
        call = Call(new_id(), team.name, route.name)
        journey = gw.journey(call)
        result = await gw.travel(gw.router.embeddings, route, body, call, journey, ticket)
        await gw.settle(call, journey, ticket, result, body, 200)
        return JSONResponse(result, headers=_headers(call, journey))

    @app.get("/v1/models")
    async def models(request: Request) -> dict[str, Any]:
        team = gw.team_of(request)
        names = [r.name for r in gw.config.routes.values() if not team.models or r.name in team.models]
        return {"object": "list", "data": [{"id": n, "object": "model", "created": 0, "owned_by": "pointsman"} for n in names]}

    @app.get("/health")
    async def health() -> dict[str, Any]:
        now = gw.signals.clock()
        open_ = sum(gw.signals.of(t).color(now) != "red" for t in gw.config.targets)
        return {"ok": True, "version": __version__, "open_tracks": open_, "tracks": len(gw.config.targets)}


def _headers(call: Call, journey: Journey) -> dict[str, str]:
    target = journey.target.id if journey.target else ""
    return {"x-pointsman-id": call.id, "x-pointsman-target": target, "x-pointsman-attempts": str(len(journey.attempts))}


class Train(StreamingResponse):
    """A stream to the app. When the app is gone before the first byte, the generator never starts and could not
    clean up after itself, so that is done here."""

    def __init__(self, content: AsyncIterator[bytes], never_left: Callable[[], Awaitable[None]], headers: dict[str, str]):
        self.left, self.never_left = False, never_left
        super().__init__(self._watch(content), media_type="text/event-stream", headers=headers)

    async def _watch(self, content: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        self.left = True
        async with aclosing(content) as parts:  # type: ignore[type-var]
            async for part in parts:
                yield part

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            if not self.left:
                await asyncio.shield(self.never_left())


async def _train(gw: Gateway, d: Departure, call: Call, journey: Journey, ticket: Ticket, body: dict[str, Any]) -> AsyncIterator[bytes]:
    """Send the stream on. The token counts we asked for are hidden from apps that did not ask."""
    wants_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    status = 499  # stays so when the app hangs up in the middle
    try:
        async for chunk in d.chunks():
            if not wants_usage:
                if not chunk.get("choices"):
                    continue
                chunk = {k: v for k, v in chunk.items() if k != "usage"}
            yield _sse(chunk)
        status = 200
        yield _sse("[DONE]")
    except Failure as f:  # too late to switch: the app has shown these words. Say so instead of ending quietly
        status = 502
        assert journey.target
        gw.signals.bad(journey.target, f)
        journey.note(journey.target, f.kind, f.detail + " (after the first words were sent)", journey.started)
        yield _sse(ApiError(502, "stream_broken", f"the answer is incomplete: {f.detail}").body())
    finally:
        await asyncio.shield(gw.settle(call, journey, ticket, d.answer(), body, status))


async def _feed(gw: Gateway) -> AsyncIterator[bytes]:
    """Every event of the gateway, live, for one open board."""
    q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    gw.listeners.add(q)
    try:
        yield b": connected\n\n"
        while True:
            try:
                yield _sse(await asyncio.wait_for(q.get(), 15))
            except asyncio.TimeoutError:  # noqa: UP041
                yield b": still here\n\n"
    finally:
        gw.listeners.discard(q)


def _board(app: FastAPI, gw: Gateway) -> None:
    def admin(request: Request) -> None:
        """The board shows teams and money: only this computer, or the admin key."""
        key = gw.config.settings.admin_key
        given = request.headers.get("authorization", "").removeprefix("Bearer ").strip() or request.query_params.get("key", "")
        if key and hmac.compare_digest(key.encode(), given.encode()):
            return
        if not key and (gw.public_board or is_local(request)):
            return
        raise HTTPException(401, "open the board with ?key=YOUR_ADMIN_KEY (settings.admin_key)")

    guard = [Depends(admin)]

    @app.get("/api/state", dependencies=guard)
    async def state() -> dict[str, Any]:
        return await gw.state()

    @app.get("/api/events", dependencies=guard)
    async def events() -> StreamingResponse:
        return StreamingResponse(_feed(gw), media_type="text/event-stream", headers={"cache-control": "no-cache"})

    @app.get("/metrics", dependencies=guard)
    async def metrics() -> Response:
        return Response(gw.metrics.render(gw.signals, [t.id for t in gw.config.targets]), media_type="text/plain; version=0.0.4")

    @app.get("/", include_in_schema=False)
    async def page() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
