"""The agent interface every agent implements, and the context it runs with.

An agent is an ordinary Python class::

    class MyAgent(Agent):
        config_model = MyConfig        # validates spec.config
        params_model = MyParams        # validates run parameters (input schema)
        output_model = MyOutput        # validates the return value (output schema)

        def run(self, ctx: AgentContext, params: MyParams) -> MyOutput:
            items = ctx.tool("rss")(url=...)
            ctx.count("discovered", len(items))
            ...

Everything an agent touches goes through ``ctx``: the tools it is allowed,
the LLM gateway bound to its budget, its private memory, the notifier and the
database. That is what makes executions observable and restrictable.
"""

from __future__ import annotations

import logging
import time
import traceback
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, ClassVar, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from agentplat.core.errors import ExecutionTimeout, ToolNotAllowed
from agentplat.core.observability import otel_span, redact
from agentplat.core.spec import AgentSpec
from agentplat.db.models import AgentMemory, ExecutionEvent, utcnow

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from agentplat.core.platform import Platform
    from agentplat.llm.gateway import BoundLLM
    from agentplat.notify.notifier import BoundNotifier


class RunParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str = "default"


class AgentOutput(BaseModel):
    summary: str
    counters: dict[str, int] = Field(default_factory=dict)
    data: dict[str, Any] = Field(default_factory=dict)
    degraded: bool = False  # ran, but without a dependency (e.g. no LLM available)


C = TypeVar("C", bound=BaseModel)


class Agent(ABC, Generic[C]):
    config_model: ClassVar[type[BaseModel]] = BaseModel
    params_model: ClassVar[type[BaseModel]] = RunParams
    output_model: ClassVar[type[AgentOutput]] = AgentOutput

    def __init__(self, spec: AgentSpec) -> None:
        self.spec = spec
        self.config: C = self.config_model.model_validate(spec.config)  # type: ignore[assignment]

    @abstractmethod
    def run(self, ctx: AgentContext, params: Any) -> AgentOutput: ...

    # Optional hook: return a Slack-ready status line for /agents status.
    def describe(self) -> str:
        return self.spec.objective


class AgentMemoryStore:
    """Agent-private key/value memory."""

    def __init__(self, platform: Platform, agent_id: str) -> None:
        self._platform = platform
        self._agent = agent_id

    def get(self, key: str, default: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._platform.db.session() as s:
            row = s.get(AgentMemory, (self._agent, key))
            return dict(row.value) if row else dict(default or {})

    def set(self, key: str, value: dict[str, Any]) -> None:
        with self._platform.db.session() as s:
            row = s.get(AgentMemory, (self._agent, key))
            if row:
                row.value = value
            else:
                s.add(AgentMemory(agent_id=self._agent, key=key, value=value))


class AgentContext:
    def __init__(
        self,
        platform: Platform,
        spec: AgentSpec,
        execution_id: str,
        deadline: float,
        llm: BoundLLM,
        notifier: BoundNotifier,
    ) -> None:
        self.platform = platform
        self.spec = spec
        self.agent_id = spec.id
        self.execution_id = execution_id
        self.deadline = deadline
        self.llm = llm
        self.notify = notifier
        self.memory = AgentMemoryStore(platform, spec.id)
        self.log = logging.getLogger(f"agent.{spec.id}")
        self.counters: dict[str, int] = {}
        self.source_urls: list[str] = []
        self.usage: dict[str, Any] = {"llm_calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}
        llm.ctx = self
        notifier.ctx = self

    # -- data access -----------------------------------------------------------------
    @contextmanager
    def db(self) -> Iterator[Session]:
        with self.platform.db.session() as s:
            yield s

    # -- accounting ------------------------------------------------------------------
    def count(self, key: str, n: int = 1) -> None:
        self.counters[key] = self.counters.get(key, 0) + n
        self.platform.metrics.items.labels(self.agent_id, key).inc(n)

    def llm_usage(self, tokens_in: int, tokens_out: int, cost: float) -> None:
        self.usage["llm_calls"] += 1
        self.usage["tokens_in"] += tokens_in
        self.usage["tokens_out"] += tokens_out
        self.usage["cost_usd"] += cost

    def note_source(self, url: str) -> None:
        if url not in self.source_urls and len(self.source_urls) < 200:
            self.source_urls.append(url)

    def check_deadline(self) -> None:
        if time.monotonic() > self.deadline:
            raise ExecutionTimeout(f"{self.agent_id} exceeded its {self.spec.budget.timeout_s}s budget")

    # -- tracing ---------------------------------------------------------------------
    def event(
        self, kind: str, name: str, status: str = "ok", duration_ms: int | None = None, **detail: Any
    ) -> None:
        # Tracing must never break a run: a failed trace write is logged and dropped.
        try:
            with self.platform.db.session() as s:
                s.add(
                    ExecutionEvent(
                        execution_id=self.execution_id,
                        ts=utcnow(),
                        kind=kind,
                        name=name[:200],
                        status=status,
                        duration_ms=duration_ms,
                        detail=redact(detail),
                    )
                )
        except Exception as e:
            self.log.warning("trace event %s/%s dropped: %s", kind, name, e)

    @contextmanager
    def span(self, kind: str, name: str, **detail: Any) -> Iterator[dict[str, Any]]:
        """Time a step; anything put in the yielded dict is stored with the event."""
        start = time.monotonic()
        extra: dict[str, Any] = {}
        with otel_span(f"{self.agent_id}.{name}", {"kind": kind, "execution_id": self.execution_id}):
            try:
                yield extra
            except Exception as e:
                self.event(
                    kind,
                    name,
                    "error",
                    int((time.monotonic() - start) * 1000),
                    **detail,
                    **extra,
                    error=f"{type(e).__name__}: {e}",
                    traceback=traceback.format_exc(limit=8),
                )
                raise
            self.event(kind, name, "ok", int((time.monotonic() - start) * 1000), **detail, **extra)

    # -- tools -----------------------------------------------------------------------
    def tool(self, name: str) -> Callable[..., Any]:
        if name not in self.spec.tools:
            raise ToolNotAllowed(f"agent '{self.agent_id}' may not use tool '{name}'")
        tool = self.platform.tools.get(name)
        metrics = self.platform.metrics

        def call(*args: Any, **kwargs: Any) -> Any:
            self.check_deadline()
            with self.span("tool", name, args=_summarise_args(kwargs)) as extra:
                try:
                    result = tool(self, *args, **kwargs)
                except Exception:
                    metrics.tool_calls.labels(self.agent_id, name, "error").inc()
                    raise
                metrics.tool_calls.labels(self.agent_id, name, "ok").inc()
                if isinstance(result, list):
                    extra["result_count"] = len(result)
                return result

        return call

    def recent_notifications(self, kind: str, limit: int = 1) -> list[Any]:
        from agentplat.db.models import Notification

        with self.platform.db.session() as s:
            return list(
                s.scalars(
                    select(Notification)
                    .where(Notification.agent_id == self.agent_id, Notification.kind == kind)
                    .order_by(Notification.ts.desc())
                    .limit(limit)
                )
            )


def _summarise_args(kwargs: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in kwargs.items():
        if isinstance(v, str | int | float | bool) or v is None:
            out[k] = v if not isinstance(v, str) else v[:300]
        else:
            out[k] = type(v).__name__
    return out
