"""Runtime, registry plugins, health, alerting, scheduler wiring."""

from __future__ import annotations

from sqlalchemy import select

from agentplat.core.scheduler import Scheduler
from agentplat.db.models import Execution, ExecutionEvent, Notification
from tests.conftest import FakeSlack

PLUGIN = """
from pydantic import BaseModel
from agentplat.core.agent import Agent, AgentOutput, RunParams
from agentplat.core.errors import ConfigError

class Cfg(BaseModel):
    behaviour: str = "ok"
    fail_times: int = 0

STATE = {"calls": 0}

class Params(RunParams):
    mode: str = "default"
    n: int = 1

class Echo(Agent[Cfg]):
    config_model = Cfg
    params_model = Params

    def run(self, ctx, params):
        STATE["calls"] += 1
        if self.config.behaviour == "boom":
            raise RuntimeError("kaboom")
        if self.config.behaviour == "config":
            raise ConfigError("bad config")
        if self.config.behaviour == "flaky" and STATE["calls"] <= self.config.fail_times:
            raise RuntimeError("transient")
        if self.config.behaviour == "forbidden_tool":
            ctx.tool("money_portfolio")()
        if self.config.behaviour == "slow":
            import time
            ctx.deadline = time.monotonic() - 1
            ctx.check_deadline()
        ctx.count("discovered", params.n)
        ctx.notify("digest", "hello", [], dedupe_key=f"echo:{ctx.execution_id}")
        return AgentOutput(summary=f"did {params.n}", data={"n": params.n})
"""


def manifest(behaviour: str = "ok", attempts: int = 2, extra: str = "") -> str:
    return (
        f"id: echo\nname: Echo\nobjective: test agent\nentrypoint: echo_plugin:Echo\n"
        f"schedules: [{{cron: '0 7 * * *', params: {{n: 2}}}}]\ntools: [rss]\n"
        f"retry: {{max_attempts: {attempts}, backoff_s: 0}}\nnotify: {{digest: briefing}}\n"
        f"config: {{behaviour: {behaviour}, fail_times: 1}}\n{extra}"
    )


def make(make_platform, behaviour="ok", attempts=2, slack=None):  # type: ignore[no-untyped-def]
    import sys

    sys.modules.pop("echo_plugin", None)
    return make_platform(
        use_repo_agents=False,
        plugins={"echo_plugin": PLUGIN},
        agents={"echo": manifest(behaviour, attempts)},
        slack=slack,
    )


def get_exec(p, exec_id):  # type: ignore[no-untyped-def]
    with p.db.session() as s:
        return s.get(Execution, exec_id)


def test_success_records_everything(make_platform) -> None:  # type: ignore[no-untyped-def]
    slack = FakeSlack()
    p = make(make_platform, slack=slack)
    ex = get_exec(p, p.runtime.run_sync("echo", "test", {"n": 3}))
    assert ex.status == "success" and ex.attempts == 1 and ex.summary == "did 3"
    assert ex.counters["discovered"] == 3 and ex.notifications_sent == 1
    assert ex.duration_ms is not None and ex.output["n"] == 3
    assert slack.messages[0]["channel"] == "C_BRIEFING"
    assert p.health.agent("echo").status == "healthy"


def test_retryable_failure_is_retried(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make(make_platform, "flaky", attempts=3)
    ex = get_exec(p, p.runtime.run_sync("echo"))
    assert ex.status == "success" and ex.attempts == 2


def test_failure_captures_error_and_traceback(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make(make_platform, "boom", attempts=2)
    exec_id = p.runtime.run_sync("echo")
    ex = get_exec(p, exec_id)
    assert ex.status == "failed" and ex.attempts == 2 and ex.error == "kaboom"
    assert "RuntimeError" in ex.traceback
    with p.db.session() as s:
        kinds = [
            e.kind for e in s.scalars(select(ExecutionEvent).where(ExecutionEvent.execution_id == exec_id))
        ]
    assert kinds.count("error") == 2


def test_non_retryable_errors_fail_immediately(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make(make_platform, "config", attempts=3)
    assert get_exec(p, p.runtime.run_sync("echo")).attempts == 1


def test_tool_allowlist_enforced(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make(make_platform, "forbidden_tool")
    ex = get_exec(p, p.runtime.run_sync("echo"))
    assert ex.status == "failed" and ex.error_type == "ToolNotAllowed" and ex.attempts == 1


def test_deadline_enforced(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make(make_platform, "slow")
    ex = get_exec(p, p.runtime.run_sync("echo"))
    assert ex.status == "failed" and ex.error_type == "ExecutionTimeout"


def test_invalid_params_rejected(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make(make_platform)
    ex = get_exec(p, p.runtime.run_sync("echo", params={"bogus": 1}))
    assert ex.status == "failed" and "invalid params" in ex.error


def test_pause_resume_and_disable(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make(make_platform)
    p.set_paused("echo", True)
    assert p.runtime.run_sync("echo") is None
    assert p.health.agent("echo").status == "paused"
    p.set_paused("echo", False)
    assert p.runtime.run_sync("echo") is not None
    p.set_disabled("echo", True)
    assert p.runtime.can_run("echo") == (False, "disabled by operator")


def test_repeated_failures_alert_once_then_reset(make_platform) -> None:  # type: ignore[no-untyped-def]
    slack = FakeSlack()
    p = make(make_platform, "boom", attempts=1, slack=slack)
    for _ in range(3):
        p.runtime.run_sync("echo")
    with p.db.session() as s:
        ops = list(s.scalars(select(Notification).where(Notification.channel_key == "ops")))
    assert len(ops) == 1 and "failed 2 times" in ops[0].text
    assert p.health.agent("echo").status == "failing"


def test_submit_runs_in_pool(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make(make_platform)
    exec_id, fut, msg = p.runtime.submit("echo", "api", {"n": 5})
    assert msg == "queued"
    fut.result(timeout=10)
    assert get_exec(p, exec_id).status == "success"


def test_scheduler_builds_jobs_from_manifests(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make(make_platform)
    sched = Scheduler(p)
    sched.sync()
    jobs = sched._sched.get_jobs()
    assert [j.id for j in jobs] == ["agent:echo:0"]
    assert jobs[0].kwargs == {"agent_id": "echo", "trigger": "schedule", "params": {"n": 2}}


def test_disabled_manifest_not_scheduled_nor_run(make_platform) -> None:  # type: ignore[no-untyped-def]
    import sys

    sys.modules.pop("echo_plugin", None)
    p = make_platform(
        use_repo_agents=False,
        plugins={"echo_plugin": PLUGIN},
        agents={"echo": manifest(extra="enabled: false\n")},
    )
    sched = Scheduler(p)
    sched.sync()
    assert sched._sched.get_jobs() == []
    assert p.runtime.run_sync("echo") is None
