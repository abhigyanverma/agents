"""In-process scheduler (APScheduler 3, see ADR 0002).

Jobs are derived from agent manifests and re-synced every few minutes when
the manifests change, so editing a cron in YAML needs no restart. Jobs only
*trigger* runs; execution, locking and history belong to the runtime.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

if TYPE_CHECKING:
    from agentplat.core.platform import Platform

log = logging.getLogger(__name__)
AGENT_JOB_PREFIX = "agent:"


class Scheduler:
    def __init__(self, platform: Platform) -> None:
        self.platform = platform
        self.tz = platform.config.timezone
        self._sched = BackgroundScheduler(
            timezone=self.tz,
            job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 3600},
        )
        self._fingerprint = ""

    @property
    def running(self) -> bool:
        return bool(self._sched.running)

    def start(self) -> None:
        self.sync()
        self._sched.add_job(self.sync, IntervalTrigger(minutes=5), id="system:sync", replace_existing=True)
        m = self.platform.maintenance
        self._sched.add_job(
            m.retention,
            CronTrigger.from_crontab("15 4 * * *", timezone=self.tz),
            id="system:retention",
            replace_existing=True,
        )
        self._sched.add_job(
            m.backup,
            CronTrigger.from_crontab(self.platform.config.backup.cron, timezone=self.tz),
            id="system:backup",
            replace_existing=True,
        )
        self._sched.add_job(
            self.platform.health.all, IntervalTrigger(minutes=10), id="system:health", replace_existing=True
        )
        self._sched.start()
        log.info("scheduler started with %d jobs", len(self._sched.get_jobs()))

    def shutdown(self) -> None:
        if self._sched.running:
            self._sched.shutdown(wait=False)

    def sync(self) -> None:
        snap = self.platform.registry.reload()
        if snap.fingerprint == self._fingerprint:
            return
        self._fingerprint = snap.fingerprint
        for job in self._sched.get_jobs():
            if job.id.startswith(AGENT_JOB_PREFIX):
                job.remove()
        for spec in snap.specs.values():
            if not spec.enabled:
                continue
            for i, sch in enumerate(spec.schedules):
                job_id = f"{AGENT_JOB_PREFIX}{spec.id}:{i}"
                self._sched.add_job(
                    self.platform.runtime.run_sync,
                    CronTrigger.from_crontab(sch.cron, timezone=self.tz),
                    id=job_id,
                    name=sch.name or f"{spec.id} {sch.cron}",
                    kwargs={"agent_id": spec.id, "trigger": "schedule", "params": sch.params},
                    replace_existing=True,
                )
        self.platform.metrics.scheduler_jobs.set(len(self._sched.get_jobs()))
        log.info("scheduler synced: %d agents", len(snap.specs))

    def upcoming(self) -> list[dict[str, Any]]:
        from agentplat.db.models import AgentState

        with self.platform.db.session() as s:
            paused = {a.agent_id for a in s.query(AgentState).filter(AgentState.paused.is_(True))}
        out = []
        for job in self._sched.get_jobs():
            nxt: datetime | None = getattr(job, "next_run_time", None)
            agent = job.kwargs.get("agent_id") if job.id.startswith(AGENT_JOB_PREFIX) else None
            out.append(
                {
                    "id": job.id,
                    "name": job.name,
                    "agent_id": agent,
                    "next_run": nxt,
                    "params": job.kwargs.get("params"),
                    "paused": agent in paused,
                    "trigger": str(job.trigger),
                }
            )
        return sorted(
            out, key=lambda j: (j["next_run"] is None, j["next_run"].timestamp() if j["next_run"] else 0)
        )

    def next_run(self, agent_id: str) -> datetime | None:
        times = [j["next_run"] for j in self.upcoming() if j["agent_id"] == agent_id and j["next_run"]]
        return min(times) if times else None
