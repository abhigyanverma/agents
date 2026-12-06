"""Agent execution runtime.

Responsibilities, in order, for every execution:

1. Respect operator state (paused / disabled) and enforce one-at-a-time per agent.
2. Persist an ``executions`` row before anything runs (``queued`` → ``running``).
3. Build a fresh ``AgentContext``: the YAML is re-read, so edits apply now.
4. Validate input params against the agent's ``params_model``.
5. Run with a cooperative deadline, retrying retryable failures with
   exponential backoff + jitter, up to the manifest's ``retry.max_attempts``.
6. Validate output against ``output_model``; persist counters, usage, errors.
7. Update metrics and health, and raise an ops alert after repeated failures.
"""

from __future__ import annotations

import logging
import random
import threading
import time
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError
from sqlalchemy import select

from agentplat.core.agent import AgentContext, AgentOutput
from agentplat.core.errors import AgentPlatError, ConfigError
from agentplat.core.observability import current_agent, current_execution, redact
from agentplat.db.models import AgentState, Execution, utcnow
from agentplat.llm.gateway import BoundLLM
from agentplat.notify.notifier import BoundNotifier

if TYPE_CHECKING:
    from agentplat.core.platform import Platform

log = logging.getLogger(__name__)


class Runtime:
    def __init__(self, platform: Platform, workers: int = 2) -> None:
        self.platform = platform
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="agent")
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._queued = 0
        self._running = 0
        self._count_lock = threading.Lock()

    # ------------------------------------------------------------------ public API
    def submit(
        self,
        agent_id: str,
        trigger: str = "manual",
        params: dict[str, Any] | None = None,
    ) -> tuple[str | None, Future[str | None] | None, str]:
        """Queue a run in the worker pool. Returns (execution_id, future, message)."""
        ok, reason = self.can_run(agent_id)
        if not ok:
            return None, None, reason
        exec_id = self._create(agent_id, trigger, params or {})
        self._bump(queued=1)
        fut = self.pool.submit(self._execute_queued, exec_id)
        return exec_id, fut, "queued"

    def run_sync(
        self,
        agent_id: str,
        trigger: str = "schedule",
        params: dict[str, Any] | None = None,
    ) -> str | None:
        """Run in the calling thread (scheduler jobs, CLI, tests)."""
        ok, reason = self.can_run(agent_id)
        if not ok:
            log.info("not running %s: %s", agent_id, reason)
            return None
        exec_id = self._create(agent_id, trigger, params or {})
        self._execute(exec_id)
        return exec_id

    def can_run(self, agent_id: str) -> tuple[bool, str]:
        try:
            spec = self.platform.registry.get(agent_id)
        except ConfigError as e:
            return False, str(e)
        if not spec.enabled:
            return False, "disabled in its manifest"
        with self.platform.db.session() as s:
            st = s.get(AgentState, agent_id)
            if st and st.disabled:
                return False, "disabled by operator"
            if st and st.paused:
                return False, "paused"
        if self._lock_for(agent_id).locked():
            return False, "already running"
        return True, "ok"

    @property
    def queue_depth(self) -> int:
        return self._queued

    @property
    def running(self) -> int:
        return self._running

    def shutdown(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------ internals
    def _lock_for(self, agent_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(agent_id, threading.Lock())

    def _bump(self, queued: int = 0, running: int = 0) -> None:
        with self._count_lock:
            self._queued += queued
            self._running += running
            self.platform.metrics.queue_depth.set(self._queued)
            self.platform.metrics.running.set(self._running)

    def _create(self, agent_id: str, trigger: str, params: dict[str, Any]) -> str:
        with self.platform.db.session() as s:
            ex = Execution(agent_id=agent_id, trigger=trigger, status="queued", params=params)
            s.add(ex)
            s.flush()
            return ex.id

    def _execute_queued(self, exec_id: str) -> str | None:
        self._bump(queued=-1)
        return self._execute(exec_id)

    def _execute(self, exec_id: str) -> str | None:
        with self.platform.db.session() as s:
            ex = s.get(Execution, exec_id)
            assert ex is not None
            agent_id, trigger, params = ex.agent_id, ex.trigger, dict(ex.params or {})

        lock = self._lock_for(agent_id)
        if not lock.acquire(blocking=False):
            self._finalise(exec_id, "skipped", error="another execution of this agent is running")
            return exec_id
        a_tok = current_agent.set(agent_id)
        e_tok = current_execution.set(exec_id)
        self._bump(running=1)
        started = time.monotonic()
        try:
            self._run_with_retries(exec_id, agent_id, params)
        finally:
            self._bump(running=-1)
            lock.release()
            elapsed = time.monotonic() - started
            with self.platform.db.session() as s:
                ex = s.get(Execution, exec_id)
                status = ex.status if ex else "unknown"
            self.platform.metrics.executions.labels(agent_id, status, trigger).inc()
            self.platform.metrics.execution_seconds.labels(agent_id).observe(elapsed)
            try:
                self.platform.health.refresh(agent_id)
                if status == "failed":
                    self.platform.health.maybe_alert(agent_id)
                elif status == "success":
                    self.platform.health.reset_alert(agent_id)
            except Exception:
                log.exception("post-execution health update failed")
            current_agent.reset(a_tok)
            current_execution.reset(e_tok)
        return exec_id

    def _run_with_retries(self, exec_id: str, agent_id: str, params: dict[str, Any]) -> None:
        try:
            spec = self.platform.registry.get(agent_id)
            agent = self.platform.registry.instantiate(spec)
            try:
                parsed = agent.params_model.model_validate(params)
            except ValidationError as e:
                raise ConfigError(f"invalid params for {agent_id}: {e}") from e
        except Exception as e:
            self._finalise(
                exec_id, "failed", error=str(e), error_type=type(e).__name__, tb=traceback.format_exc()
            )
            return

        with self.platform.db.session() as s:
            ex = s.get(Execution, exec_id)
            assert ex is not None
            ex.status, ex.started_at = "running", utcnow()

        deadline = time.monotonic() + spec.budget.timeout_s
        attempts = 0
        last_exc: BaseException | None = None
        last_tb = ""
        ctx: AgentContext | None = None
        while attempts < spec.retry.max_attempts:
            attempts += 1
            llm = BoundLLM(self.platform.llm, spec, exec_id)
            notifier = BoundNotifier(self.platform.notifier, agent_id, exec_id, spec.notify)
            ctx = AgentContext(self.platform, spec, exec_id, deadline, llm, notifier)
            ctx.event("step", f"attempt {attempts} started", params=params)
            try:
                out = agent.run(ctx, parsed)
                if not isinstance(out, AgentOutput):
                    raise TypeError(f"{agent_id}.run() must return AgentOutput, got {type(out).__name__}")
                out = agent.output_model.model_validate(out.model_dump())
                self._finalise(exec_id, "success", ctx=ctx, attempts=attempts, output=out)
                return
            except Exception as e:
                last_exc, last_tb = e, traceback.format_exc()
                retryable = (isinstance(e, AgentPlatError) and e.retryable) or not isinstance(
                    e, AgentPlatError
                )
                ctx.event(
                    "error",
                    f"attempt {attempts} failed",
                    "error",
                    error=f"{type(e).__name__}: {e}",
                    traceback=last_tb,
                    retryable=retryable,
                )
                log.warning("attempt %d of %s failed: %s", attempts, agent_id, e)
                if not retryable or attempts >= spec.retry.max_attempts:
                    break
                delay = spec.retry.backoff_s * 2 ** (attempts - 1) * (0.5 + random.random())
                if time.monotonic() + delay >= deadline:
                    break
                time.sleep(delay)
        assert last_exc is not None
        self._finalise(
            exec_id,
            "failed",
            ctx=ctx,
            attempts=attempts,
            error=str(last_exc),
            error_type=type(last_exc).__name__,
            tb=last_tb,
        )

    def _finalise(
        self,
        exec_id: str,
        status: str,
        *,
        ctx: AgentContext | None = None,
        attempts: int = 0,
        output: AgentOutput | None = None,
        error: str | None = None,
        error_type: str | None = None,
        tb: str | None = None,
    ) -> None:
        from agentplat.db.models import Notification

        with self.platform.db.session() as s:
            ex = s.get(Execution, exec_id)
            assert ex is not None
            ex.status = status
            ex.finished_at = utcnow()
            if ex.started_at:
                ex.duration_ms = int((ex.finished_at - ex.started_at).total_seconds() * 1000)
            ex.attempts = attempts
            if ctx:
                counters = dict(ctx.counters)
                if output:
                    for k, v in output.counters.items():
                        counters.setdefault(k, v)
                ex.counters = counters
                ex.llm_calls = ctx.usage["llm_calls"]
                ex.tokens_in = ctx.usage["tokens_in"]
                ex.tokens_out = ctx.usage["tokens_out"]
                ex.cost_usd = round(ctx.usage["cost_usd"], 6)
                ex.notifications_sent = len(
                    s.scalars(
                        select(Notification.id).where(
                            Notification.execution_id == exec_id, Notification.status.in_(("sent", "dry_run"))
                        )
                    ).all()
                )
            if output:
                ex.summary = output.summary[:2000]
                ex.output = redact(
                    {
                        **output.data,
                        "degraded": output.degraded,
                        "sources": (ctx.source_urls[:50] if ctx else []),
                    }
                )
            elif ctx:
                ex.output = {"sources": ctx.source_urls[:50]}
            if error:
                ex.error = redact(error)[:4000]
                ex.error_type = error_type
                ex.traceback = redact(tb or "")[-8000:]
