"""Structured logging, secret redaction, Prometheus metrics and optional OpenTelemetry.

Every log line carries ``agent_id`` and ``execution_id`` from context
variables, so a single execution can be followed across modules. Secrets are
scrubbed twice: known token shapes by regex, and any field whose name looks
like a credential.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
import traceback
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

current_agent: contextvars.ContextVar[str | None] = contextvars.ContextVar("agent_id", default=None)
current_execution: contextvars.ContextVar[str | None] = contextvars.ContextVar("execution_id", default=None)

# ---------------------------------------------------------------------------- redaction

_TOKEN_PATTERNS = [
    re.compile(r"xox[abposr]-[A-Za-z0-9-]{10,}"),  # Slack bot/user tokens
    re.compile(r"xapp-[A-Za-z0-9-]{10,}"),  # Slack app tokens
    re.compile(r"gsk_[A-Za-z0-9]{20,}"),  # Groq
    re.compile(r"sk-or-[A-Za-z0-9-]{20,}"),  # OpenRouter
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),  # generic OpenAI-style
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),  # Google API keys
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"(?i)(api[_-]?key|token|secret|password)=([^&\s\"']+)"),
]
_SENSITIVE_KEYS = re.compile(r"(?i)(token|secret|password|api[_-]?key|authorization|cookie|signing)")


def redact(value: Any) -> Any:
    """Return a copy of ``value`` with credentials replaced by ``[REDACTED]``."""
    if isinstance(value, str):
        out = value
        for pat in _TOKEN_PATTERNS:
            if pat.groups >= 2:
                out = pat.sub(lambda m: f"{m.group(1)}=[REDACTED]", out)
            else:
                out = pat.sub("[REDACTED]", out)
        return out
    if isinstance(value, dict):
        return {
            k: ("[REDACTED]" if _SENSITIVE_KEYS.search(str(k)) and v else redact(v)) for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(v) for v in value]
    return value


# ---------------------------------------------------------------------------- logging


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": redact(record.getMessage()),
        }
        agent = getattr(record, "agent_id", None) or current_agent.get()
        execution = getattr(record, "execution_id", None) or current_execution.get()
        if agent:
            payload["agent_id"] = agent
        if execution:
            payload["execution_id"] = execution
        extra = getattr(record, "data", None)
        if extra:
            payload["data"] = redact(extra)
        if record.exc_info:
            payload["exc"] = redact("".join(traceback.format_exception(*record.exc_info)))
        return json.dumps(payload, default=str, ensure_ascii=False)


class ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        agent = current_agent.get()
        prefix = f"[{agent}] " if agent else ""
        base = f"{record.levelname[:4]} {record.name}: {prefix}{redact(record.getMessage())}"
        if record.exc_info:
            base += "\n" + redact("".join(traceback.format_exception(*record.exc_info)))
        return base


def configure_logging(level: str = "INFO", fmt: str = "json") -> None:
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_agentplat", False):
            root.removeHandler(h)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if fmt == "json" else ConsoleFormatter())
    handler._agentplat = True  # type: ignore[attr-defined]
    root.addHandler(handler)
    root.setLevel(level.upper())
    for noisy in (
        "httpx",
        "httpcore",
        "apscheduler.executors",
        "slack_bolt",
        "slack_sdk",
        "alembic.runtime.plugins",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def log_data(logger: logging.Logger, level: int, msg: str, **data: Any) -> None:
    logger.log(level, msg, extra={"data": data})


# ---------------------------------------------------------------------------- metrics


class Metrics:
    """All Prometheus series in one place, on a private registry (test-friendly)."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        r = self.registry
        self.executions = Counter(
            "agent_executions_total",
            "Agent executions by final status",
            ["agent", "status", "trigger"],
            registry=r,
        )
        self.execution_seconds = Histogram(
            "agent_execution_duration_seconds",
            "Agent execution wall time",
            ["agent"],
            buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1200),
            registry=r,
        )
        self.items = Counter(
            "agent_items_total",
            "Items processed by agents",
            ["agent", "counter"],
            registry=r,
        )
        self.agent_health = Gauge(
            "agent_health",
            "1 healthy, 0.5 degraded/stale, 0 failing; -1 paused",
            ["agent"],
            registry=r,
        )
        self.llm_requests = Counter(
            "llm_requests_total",
            "LLM requests",
            ["provider", "model", "status"],
            registry=r,
        )
        self.llm_tokens = Counter(
            "llm_tokens_total",
            "LLM tokens",
            ["provider", "model", "direction"],
            registry=r,
        )
        self.llm_latency = Histogram(
            "llm_request_duration_seconds",
            "LLM latency",
            ["provider", "model"],
            buckets=(0.25, 0.5, 1, 2, 4, 8, 16, 32, 64),
            registry=r,
        )
        self.llm_cost = Counter("llm_cost_usd_total", "Estimated LLM spend", ["provider"], registry=r)
        self.provider_up = Gauge(
            "llm_provider_available",
            "1 if the model is usable now (key, quota, not cooling down)",
            ["provider", "model"],
            registry=r,
        )
        self.http_requests = Counter(
            "external_http_requests_total",
            "Outbound HTTP calls",
            ["tool", "host", "status"],
            registry=r,
        )
        self.tool_calls = Counter(
            "tool_calls_total",
            "Tool invocations",
            ["agent", "tool", "status"],
            registry=r,
        )
        self.notifications = Counter(
            "notifications_total",
            "Notifications by delivery status",
            ["agent", "channel", "status"],
            registry=r,
        )
        self.queue_depth = Gauge("executor_queue_depth", "Executions queued, not yet started", registry=r)
        self.running = Gauge("executor_running", "Executions in progress", registry=r)
        self.scheduler_jobs = Gauge("scheduler_jobs", "Scheduled jobs", registry=r)
        self.db_up = Gauge("database_up", "1 if the database answers", registry=r)
        self.slack_connected = Gauge("slack_socket_connected", "1 if Socket Mode is connected", registry=r)


# ---------------------------------------------------------------------------- tracing

_otel_tracer: Any = None


def configure_otel(service_name: str = "agentplat") -> bool:
    """Enable OTLP export when OTEL_EXPORTER_OTLP_ENDPOINT is set and the extra is installed."""
    global _otel_tracer
    import os

    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        logging.getLogger(__name__).warning("OTEL endpoint set but opentelemetry extra not installed")
        return False
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    _otel_tracer = trace.get_tracer("agentplat")
    return True


@contextmanager
def otel_span(name: str, attrs: dict[str, Any] | None = None) -> Any:
    if _otel_tracer is None:
        yield None
        return
    with _otel_tracer.start_as_current_span(name) as span:
        for k, v in (attrs or {}).items():
            if isinstance(v, str | int | float | bool):
                span.set_attribute(k, v)
        yield span
