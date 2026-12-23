"""Prometheus metrics, and OpenTelemetry traces when an exporter is configured."""

from __future__ import annotations

import os
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from .register import Call
from .signals import Signals

BUCKETS = (0.1, 0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120)


class Metrics:
    def __init__(self) -> None:
        self.registry = r = CollectorRegistry()
        self.calls = Counter("pointsman_calls_total", "Calls from apps", ["team", "route", "status"], registry=r)
        self.attempts = Counter("pointsman_attempts_total", "Attempts at models", ["target", "result"], registry=r)
        self.saved = Counter("pointsman_saved_calls_total", "Calls answered after another model had failed", ["route"], registry=r)
        self.tokens = Counter("pointsman_tokens_total", "Tokens", ["team", "target", "direction"], registry=r)
        self.cost = Counter("pointsman_cost_usd_total", "Cost in USD", ["team", "target"], registry=r)
        self.seconds = Histogram("pointsman_call_seconds", "Time until the answer was complete", ["route"], buckets=BUCKETS, registry=r)
        self.signal = Gauge("pointsman_signal", "2 green, 1 amber, 0 red", ["target"], registry=r)

    def record(self, call: Call) -> None:
        self.calls.labels(call.team, call.route, str(call.status)).inc()
        for a in call.attempts:
            self.attempts.labels(a["target"], a["result"]).inc()
        if call.saved:
            self.saved.labels(call.route).inc()
        if call.target:
            self.tokens.labels(call.team, call.target, "in").inc(call.tokens_in)
            self.tokens.labels(call.team, call.target, "out").inc(call.tokens_out)
            self.cost.labels(call.team, call.target).inc(call.cost)
        self.seconds.labels(call.route).observe(call.seconds)

    def render(self, signals: Signals, targets: list[str]) -> bytes:
        now = signals.clock()
        for t in targets:
            self.signal.labels(t).set({"green": 2, "amber": 1, "red": 0}[signals.of(t).color(now)])
        return generate_latest(self.registry)


class Tracer:
    """One span per call with an event per attempt. Off unless OTEL_EXPORTER_OTLP_ENDPOINT is set."""

    def __init__(self, provider: Any = None):
        self.tracer = provider.get_tracer("pointsman") if provider else self._from_environment()

    @staticmethod
    def _from_environment() -> Any:
        if not (os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")):
            return None
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
        except ImportError:
            raise RuntimeError("tracing needs: pip install 'pointsman[otel]'") from None
        provider = TracerProvider(resource=Resource.create({"service.name": "pointsman"}))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        return provider.get_tracer("pointsman")

    def record(self, call: Call) -> None:
        if self.tracer is None:
            return
        start = int(call.at * 1e9)
        span = self.tracer.start_span(f"chat {call.route}", start_time=start, attributes={
            "gen_ai.operation.name": "chat", "gen_ai.request.model": call.route, "gen_ai.response.model": call.target,
            "gen_ai.usage.input_tokens": call.tokens_in, "gen_ai.usage.output_tokens": call.tokens_out,
            "pointsman.team": call.team, "pointsman.attempts": len(call.attempts), "pointsman.cost_usd": call.cost,
            "http.response.status_code": call.status})
        at = call.at
        for a in call.attempts:
            at += a["seconds"]
            span.add_event("attempt", {"target": a["target"], "result": a["result"], "detail": a["detail"]}, int(at * 1e9))
        span.end(end_time=start + int(call.seconds * 1e9))
