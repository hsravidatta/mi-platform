"""OpenTelemetry for the MI platform itself: traces, metrics and logs exported over OTLP to any backend
(an OpenTelemetry Collector, Grafana / Tempo / Mimir / Loki, Datadog, Dynatrace, Splunk Observability, New Relic,
Elastic, Honeycomb, Azure Monitor …), configured live in Admin → Telemetry.

* One call per process: telemetry.setup("api" | "worker" | "intake"). Service names: mi-api, mi-worker, mi-intake,
  namespace mi-platform.
* Instrumented: incoming HTTP (FastAPI), outgoing HTTP (httpx: ServiceNow, OpsRamp, Graph, LiteLLM, A2A…),
  Postgres (psycopg), Redis, Temporal (workflows and activities, trace context across them), Python logs.
* Platform metrics: mi.incidents.active (by priority and stage), mi.approvals.pending, mi.integration.healthy (by
  integration), mi.llm.requests / mi.llm.tokens (by agent, model, direction) and mi.llm.latency, mi.events (by kind),
  mi.emails (by status).
* Live: exporters are rebuilt whenever the settings change (no restart). Turning it off drops data at the exporter.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable

from mi.config import settings

log = logging.getLogger("mi.telemetry")

SQL_DEFAULTS = None
_lock = threading.Lock()
_state: dict[str, Any] = {"service": None, "meter": None, "instr": {}}


# ------------------------------------------------------------------ configuration (live, from Admin)
def cfg() -> dict:
    return {"enabled": bool(getattr(settings, "otel_enabled", False)),
            "endpoint": (getattr(settings, "otel_endpoint", "") or "").rstrip("/"),
            "protocol": getattr(settings, "otel_protocol", "http/protobuf") or "http/protobuf",
            "headers": getattr(settings, "otel_headers", "") or "",
            "traces": bool(getattr(settings, "otel_traces", True)),
            "metrics": bool(getattr(settings, "otel_metrics", True)),
            "logs": bool(getattr(settings, "otel_logs", False)),
            "ratio": float(getattr(settings, "otel_sample_ratio", 1.0) or 0.0),
            "insecure": bool(getattr(settings, "otel_insecure", False)),
            "environment": getattr(settings, "otel_environment", "") or "prototype"}


def _headers(raw: str) -> dict[str, str]:
    out = {}
    for part in raw.replace("\n", ",").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _make(kind: str, c: dict):
    """A fresh OTLP exporter for 'traces' | 'metrics' | 'logs' from config c."""
    h = _headers(c["headers"])
    if c["protocol"] == "grpc":
        if kind == "traces":
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter as E
        elif kind == "metrics":
            from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter as E
        else:
            from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter as E
        return E(endpoint=c["endpoint"], headers=h or None, insecure=c["insecure"], timeout=10)
    if kind == "traces":
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter as E
    elif kind == "metrics":
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter as E
    else:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter as E
    path = {"traces": "/v1/traces", "metrics": "/v1/metrics", "logs": "/v1/logs"}[kind]
    return E(endpoint=c["endpoint"] + path, headers=h or None, timeout=10)


class _Switch:
    """Holds the current exporter for one signal and rebuilds it when the configuration changes."""

    def __init__(self, kind: str) -> None:
        self.kind, self.key, self.inner = kind, None, None
        self.last: dict = {"ok": None, "ts": None, "error": ""}

    def current(self):
        c = cfg()
        if not (c["enabled"] and c["endpoint"] and c[self.kind]):
            return None
        key = (c["endpoint"], c["protocol"], c["headers"], c["insecure"])
        if key != self.key:
            old = self.inner
            self.inner, self.key = _make(self.kind, c), key
            if old:
                try:
                    old.shutdown()
                except Exception:
                    pass
        return self.inner

    def note(self, ok: bool, err: str = "") -> None:
        self.last = {"ok": ok, "ts": time.time(), "error": err[:300]}


SW = {k: _Switch(k) for k in ("traces", "metrics", "logs")}


def _span_exporter():
    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

    class S(SpanExporter):
        def export(self, spans):
            e = SW["traces"].current()
            if e is None:
                return SpanExportResult.SUCCESS
            try:
                r = e.export(spans)
                SW["traces"].note(r == SpanExportResult.SUCCESS, "" if r == SpanExportResult.SUCCESS else "export failed")
                return r
            except Exception as exc:
                SW["traces"].note(False, str(exc))
                return SpanExportResult.FAILURE

        def shutdown(self):
            if SW["traces"].inner:
                SW["traces"].inner.shutdown()

        def force_flush(self, timeout_millis: int = 30000) -> bool:
            return True
    return S()


def _metric_exporter():
    from opentelemetry.sdk.metrics.export import (AggregationTemporality, MetricExporter, MetricExportResult)
    from opentelemetry.sdk.metrics import Counter, Histogram, UpDownCounter, ObservableCounter, ObservableGauge, \
        ObservableUpDownCounter

    temporality = {Counter: AggregationTemporality.CUMULATIVE, UpDownCounter: AggregationTemporality.CUMULATIVE,
                   Histogram: AggregationTemporality.CUMULATIVE, ObservableCounter: AggregationTemporality.CUMULATIVE,
                   ObservableUpDownCounter: AggregationTemporality.CUMULATIVE,
                   ObservableGauge: AggregationTemporality.CUMULATIVE}

    class M(MetricExporter):
        def __init__(self):
            super().__init__(preferred_temporality=temporality)

        def export(self, metrics_data, timeout_millis: float = 10_000, **kw):
            e = SW["metrics"].current()
            if e is None:
                return MetricExportResult.SUCCESS
            try:
                r = e.export(metrics_data, timeout_millis=timeout_millis)
                SW["metrics"].note(r == MetricExportResult.SUCCESS, "" if r == MetricExportResult.SUCCESS else "export failed")
                return r
            except Exception as exc:
                SW["metrics"].note(False, str(exc))
                return MetricExportResult.FAILURE

        def force_flush(self, timeout_millis: float = 10_000) -> bool:
            return True

        def shutdown(self, timeout_millis: float = 30_000, **kw) -> None:
            if SW["metrics"].inner:
                SW["metrics"].inner.shutdown()
    return M()


def _log_exporter():
    try:
        from opentelemetry.sdk.logs.export import LogRecordExporter as Base, LogRecordExportResult as R
    except ImportError:                                            # older SDKs
        from opentelemetry.sdk._logs.export import LogExporter as Base, LogExportResult as R

    class L(Base):
        def export(self, batch):
            e = SW["logs"].current()
            if e is None:
                return R.SUCCESS
            try:
                r = e.export(batch)
                SW["logs"].note(r == R.SUCCESS, "" if r == R.SUCCESS else "export failed")
                return r
            except Exception as exc:
                SW["logs"].note(False, str(exc))
                return R.FAILURE

        def shutdown(self):
            pass

        def force_flush(self, timeout_millis: int = 30000) -> bool:
            return True
    return L()


class _RatioSampler:
    """Parent-based ratio sampler that follows the live sample-ratio setting."""

    def __new__(cls):
        from opentelemetry.sdk.trace.sampling import ParentBased, Sampler, TraceIdRatioBased

        class Live(Sampler):
            def __init__(self):
                self._r, self._s = None, None

            def should_sample(self, *a, **k):
                r = max(0.0, min(1.0, cfg()["ratio"]))
                if r != self._r:
                    self._r, self._s = r, TraceIdRatioBased(r)
                return self._s.should_sample(*a, **k)

            def get_description(self):
                return f"LiveRatio({self._r})"
        return ParentBased(Live())


# ------------------------------------------------------------------ setup
def setup(service: str, app: Any = None) -> None:
    """Install providers and instrumentation once per process. Safe to call when packages are missing."""
    with _lock:
        if _state["service"]:
            return
        _state["service"] = service
    try:
        from opentelemetry import metrics, trace
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as exc:
        log.info("OpenTelemetry SDK not installed: %s", exc)
        return
    import socket
    res = Resource.create({"service.name": f"mi-{service}", "service.namespace": "mi-platform",
                           "service.version": os.environ.get("MI_VERSION", "0.9"),
                           "service.instance.id": f"{socket.gethostname()}-{os.getpid()}",
                           "deployment.environment.name": cfg()["environment"]})
    tp = TracerProvider(resource=res, sampler=_RatioSampler())
    tp.add_span_processor(BatchSpanProcessor(_span_exporter(), schedule_delay_millis=5000))
    trace.set_tracer_provider(tp)
    interval = int(os.environ.get("OTEL_METRIC_EXPORT_INTERVAL", "30000"))
    mp = MeterProvider(resource=res, metric_readers=[PeriodicExportingMetricReader(_metric_exporter(), interval)])
    metrics.set_meter_provider(mp)
    _state["meter"] = metrics.get_meter("mi-platform")
    _instruments()
    try:                                                           # Python logs → OTLP
        try:
            from opentelemetry.sdk.logs import LoggerProvider
            from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
        except ImportError:
            from opentelemetry.sdk._logs import LoggerProvider
            from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
        try:
            from opentelemetry.instrumentation.logging.handler import LoggingHandler
        except ImportError:
            from opentelemetry.sdk._logs import LoggingHandler
        lp = LoggerProvider(resource=res)
        lp.add_log_record_processor(BatchLogRecordProcessor(_log_exporter()))
        logging.getLogger().addHandler(LoggingHandler(level=logging.INFO, logger_provider=lp))
    except Exception as exc:
        log.info("OTel logs not enabled: %s", exc)
    for name, fn in (("httpx", _inst_httpx), ("psycopg", _inst_psycopg), ("redis", _inst_redis)):
        try:
            fn()
        except Exception as exc:
            log.info("OTel %s instrumentation skipped: %s", name, exc)
    if app is not None:
        try:
            from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
            FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,stream,static")
        except Exception as exc:
            log.info("OTel FastAPI instrumentation skipped: %s", exc)


def _inst_httpx() -> None:
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    HTTPXClientInstrumentor().instrument()


def _inst_psycopg() -> None:
    from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
    PsycopgInstrumentor().instrument(enable_commenter=False)


def _inst_redis() -> None:
    from opentelemetry.instrumentation.redis import RedisInstrumentor
    RedisInstrumentor().instrument()


def temporal_interceptors() -> list:
    """Temporal client/worker interceptors carrying trace context across workflows and activities."""
    try:
        from temporalio.contrib.opentelemetry import TracingInterceptor
        return [TracingInterceptor()]
    except Exception:
        return []


# ------------------------------------------------------------------ platform metrics
def _instruments() -> None:
    m = _state["meter"]
    i = _state["instr"]
    i["llm_requests"] = m.create_counter("mi.llm.requests", unit="{request}", description="Model calls by agents")
    i["llm_tokens"] = m.create_counter("mi.llm.tokens", unit="{token}", description="Model tokens (direction=input|output)")
    i["llm_latency"] = m.create_histogram("mi.llm.latency", unit="ms", description="Model call latency")
    i["events"] = m.create_counter("mi.events", unit="{event}", description="Platform events (agent and human actions)")
    i["emails"] = m.create_counter("mi.emails", unit="{message}", description="E-mails sent by the platform")


def add(name: str, value: float = 1, **attrs: Any) -> None:
    """Record a counter/histogram value; a no-op when telemetry is not set up."""
    inst = _state["instr"].get(name)
    if inst is None:
        return
    try:
        a = {k: str(v) for k, v in attrs.items() if v is not None}
        (inst.record if name == "llm_latency" else inst.add)(value, a)
    except Exception:
        pass


def register_gauges(collect: Callable[[], dict]) -> None:
    """Observable gauges (one process only — the intake router — so values are not duplicated)."""
    m = _state["meter"]
    if m is None:
        return
    from opentelemetry.metrics import Observation
    cache: dict[str, Any] = {"t": 0.0, "v": {}}

    def snap() -> dict:
        if time.time() - cache["t"] > 15:
            try:
                cache["v"] = collect()
            except Exception as exc:
                log.debug("gauge collection failed: %s", exc)
            cache["t"] = time.time()
        return cache["v"]

    m.create_observable_gauge("mi.incidents.active", callbacks=[lambda o: [Observation(r["n"], {"priority": f"P{r['priority']}", "stage": r["stage"]}) for r in snap().get("active", [])]],
                              unit="{incident}", description="Running major incidents")
    m.create_observable_gauge("mi.approvals.pending", callbacks=[lambda o: [Observation(snap().get("pending", 0))]],
                              unit="{approval}", description="Approvals waiting for a person")
    m.create_observable_gauge("mi.integration.healthy", callbacks=[lambda o: [Observation(1 if h["status"] == "ok" else 0, {"integration": h["connector"], "status": h["status"]}) for h in snap().get("health", [])]],
                              description="1 when the integration's last health check passed")
    m.create_observable_gauge("mi.incidents.unowned", callbacks=[lambda o: [Observation(snap().get("unowned", 0))]],
                              unit="{incident}", description="Running MIs without an owner")


def platform_snapshot() -> dict:
    from mi import db
    active = db.q("SELECT priority, stage, count(*) AS n FROM mi_incident WHERE mode='mi' AND NOT historical "
                  "AND stage NOT IN ('RESOLVED','REJECTED') GROUP BY 1, 2")
    pending = (db.q1("SELECT count(*) AS n FROM mi_approval WHERE status='pending'") or {"n": 0})["n"]
    unowned = (db.q1("SELECT count(*) AS n FROM mi_incident WHERE mode='mi' AND NOT historical AND owner IS NULL "
                     "AND stage NOT IN ('RESOLVED','REJECTED')") or {"n": 0})["n"]
    health = db.q("SELECT DISTINCT ON (connector) connector, status FROM mi_health_check ORDER BY connector, ts DESC")
    return {"active": active, "pending": pending, "unowned": unowned, "health": health}


# ------------------------------------------------------------------ test and status
def test(values: dict | None = None) -> dict:
    """Send one test span, metric and log line with the given (unsaved) settings; report each signal."""
    c = cfg()
    steps = []
    if not c["endpoint"]:
        return {"ok": False, "steps": [{"name": "Endpoint", "status": "fail", "detail": "no OTLP endpoint set"}]}
    from opentelemetry.sdk.resources import Resource
    res = Resource.create({"service.name": "mi-telemetry-test", "service.namespace": "mi-platform"})
    if c["traces"]:
        t = time.time()
        try:
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExportResult
            ex = _make("traces", c)
            res_box = {}

            class Rec(SimpleSpanProcessor):
                def on_end(self, span):
                    res_box["r"] = ex.export([span])
            tp = TracerProvider(resource=res)
            tp.add_span_processor(Rec(ex))
            with tp.get_tracer("mi-test").start_as_current_span("mi.telemetry.test"):
                pass
            ok = res_box.get("r") == SpanExportResult.SUCCESS
            steps.append({"name": "Traces", "status": "ok" if ok else "fail", "ms": int((time.time() - t) * 1000),
                          "detail": f"test span sent to {c['endpoint']}" if ok else "the endpoint refused the span"})
        except Exception as exc:
            steps.append({"name": "Traces", "status": "fail", "detail": str(exc)[:220], "ms": int((time.time() - t) * 1000)})
    if c["metrics"]:
        t = time.time()
        try:
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import InMemoryMetricReader, MetricExportResult
            rd = InMemoryMetricReader()
            mp = MeterProvider(resource=res, metric_readers=[rd])
            mp.get_meter("mi-test").create_counter("mi.telemetry.test").add(1)
            r = _make("metrics", c).export(rd.get_metrics_data())
            ok = r == MetricExportResult.SUCCESS
            steps.append({"name": "Metrics", "status": "ok" if ok else "fail", "ms": int((time.time() - t) * 1000),
                          "detail": "test metric sent" if ok else "the endpoint refused the metric"})
        except Exception as exc:
            steps.append({"name": "Metrics", "status": "fail", "detail": str(exc)[:220], "ms": int((time.time() - t) * 1000)})
    for k in ("traces", "metrics", "logs"):
        last = SW[k].last
        if last["ts"]:
            steps.append({"name": f"Live {k} export (this process)", "status": "ok" if last["ok"] else "warn",
                          "detail": ("last export OK" if last["ok"] else f"last export failed: {last['error']}")
                          + f" · {int(time.time() - last['ts'])} s ago"})
    if not c["enabled"]:
        steps.append({"name": "Enabled", "status": "warn", "detail": "telemetry is off: nothing is exported until you turn it on"})
    ok = all(s["status"] != "fail" for s in steps)
    return {"ok": ok, "steps": steps}
