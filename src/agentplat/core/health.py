"""Agent and platform health, and repeated-failure alerting."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from agentplat.db.models import AgentState, Execution, utcnow

if TYPE_CHECKING:
    from agentplat.core.platform import Platform

HEALTH_VALUE = {
    "healthy": 1.0,
    "new": 1.0,
    "degraded": 0.5,
    "stale": 0.5,
    "failing": 0.0,
    "paused": -1.0,
    "disabled": -1.0,
}


@dataclass
class AgentHealth:
    agent_id: str
    status: str  # healthy|degraded|stale|failing|paused|disabled|new
    reason: str
    consecutive_failures: int
    last_success: datetime | None
    last_failure: datetime | None
    last_status: str | None
    last_execution_id: str | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class HealthService:
    def __init__(self, platform: Platform) -> None:
        self.platform = platform

    def agent(self, agent_id: str) -> AgentHealth:
        p = self.platform
        with p.db.session() as s:
            st = s.get(AgentState, agent_id)
            recent = list(
                s.scalars(
                    select(Execution)
                    .where(Execution.agent_id == agent_id, Execution.status.in_(("success", "failed")))
                    .order_by(Execution.queued_at.desc())
                    .limit(20)
                )
            )
        streak = 0
        for ex in recent:
            if ex.status != "failed":
                break
            streak += 1
        last_ok = next((e.finished_at for e in recent if e.status == "success"), None)
        last_fail = next((e.finished_at for e in recent if e.status == "failed"), None)
        last = recent[0] if recent else None
        spec = p.registry.snapshot.specs.get(agent_id)

        def mk(status: str, reason: str) -> AgentHealth:
            return AgentHealth(
                agent_id,
                status,
                reason,
                streak,
                last_ok,
                last_fail,
                last.status if last else None,
                last.id if last else None,
            )

        if spec is None:
            return mk("disabled", "manifest missing or invalid")
        if not spec.enabled or (st and st.disabled):
            return mk("disabled", "disabled")
        if st and st.paused:
            return mk("paused", st.note or "paused by operator")
        if not recent:
            return mk("new", "no runs yet")
        if streak >= p.config.alerts.consecutive_failures:
            return mk("failing", f"{streak} consecutive failures")
        if streak:
            return mk("degraded", "last run failed")
        if last and (last.output or {}).get("degraded"):
            return mk("degraded", "last run completed without a dependency (see execution)")
        if last_ok and spec.schedules:
            interval = _min_interval(spec.schedules[0].cron, p.config.timezone)
            if interval and utcnow() - last_ok > interval * 2 + timedelta(hours=1):
                return mk("stale", f"no success since {last_ok:%Y-%m-%d %H:%M} UTC")
        return mk("healthy", "ok")

    def refresh(self, agent_id: str) -> AgentHealth:
        h = self.agent(agent_id)
        self.platform.metrics.agent_health.labels(agent_id).set(HEALTH_VALUE.get(h.status, 0))
        return h

    def all(self) -> list[AgentHealth]:
        return [self.refresh(a) for a in self.platform.registry.ids()]

    def maybe_alert(self, agent_id: str) -> None:
        h = self.agent(agent_id)
        threshold = self.platform.config.alerts.consecutive_failures
        if h.consecutive_failures < threshold:
            return
        with self.platform.db.session() as s:
            st = s.get(AgentState, agent_id)
            if st is None:
                st = AgentState(agent_id=agent_id, alerted_failure_streak=0)
                s.add(st)
            if (st.alerted_failure_streak or 0) >= threshold:
                return  # already alerted for this streak
            st.alerted_failure_streak = h.consecutive_failures
        with self.platform.db.session() as s:
            ex = s.get(Execution, h.last_execution_id) if h.last_execution_id else None
            err = (ex.error or "")[:300] if ex else ""
        from agentplat.notify import blocks as B

        text = f":rotating_light: {agent_id} has failed {h.consecutive_failures} times in a row: {err}"
        self.platform.notifier.ops(
            text,
            agent_id=agent_id,
            blocks=[
                B.header(f"🚨 {agent_id} is failing"),
                B.section(
                    f"*{h.consecutive_failures} consecutive failures.*\nLast error: `{B.esc(err) or 'n/a'}`"
                ),
                B.context(f"Execution `{h.last_execution_id}` · open the dashboard for the full trace"),
            ],
        )

    def reset_alert(self, agent_id: str) -> None:
        with self.platform.db.session() as s:
            st = s.get(AgentState, agent_id)
            if st and st.alerted_failure_streak:
                st.alerted_failure_streak = 0

    def platform_status(self) -> dict[str, Any]:
        p = self.platform
        db_ok = p.db.ping()
        p.metrics.db_up.set(1 if db_ok else 0)
        sched = p.scheduler.running if p.scheduler else False
        slack = p.slack_app.connected if p.slack_app else False
        p.metrics.slack_connected.set(1 if slack else 0)
        models = p.llm.status()
        llm_ok = any(m["available"] for m in models)
        agents = self.all()
        failing = [a.agent_id for a in agents if a.status == "failing"]
        overall = "ok" if db_ok and sched and not failing else ("down" if not db_ok else "degraded")
        return {
            "status": overall,
            "database": db_ok,
            "scheduler": sched,
            "slack": {"bot_token": p.notifier.live, "socket_connected": slack},
            "llm_available": llm_ok,
            "failing_agents": failing,
            "registry_errors": p.registry.snapshot.errors,
            "queue_depth": p.runtime.queue_depth,
            "running": p.runtime.running,
        }


def _min_interval(cron: str, tz: str) -> timedelta | None:
    try:
        trig = CronTrigger.from_crontab(cron, timezone=tz)
        now = datetime.now(trig.timezone)
        first = trig.get_next_fire_time(None, now)
        second = trig.get_next_fire_time(first, first + timedelta(seconds=1)) if first else None
        return (second - first) if first and second else None
    except Exception:
        return None
