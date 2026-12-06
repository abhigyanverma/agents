"""Web app (probes, metrics, dashboard, auth, CSRF), maintenance (backup/restore/retention/export), migrations."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from agentplat.core.maintenance import Maintenance
from agentplat.db.models import Execution, ExecutionEvent, LLMCall, PortfolioSnapshot, utcnow
from agentplat.web.app import create_app
from tests.conftest import FakeSlack


@pytest.fixture
def client(make_platform):  # type: ignore[no-untyped-def]
    p = make_platform(slack=FakeSlack(), money=False)
    p.runtime.run_sync("finance")  # one failed execution to render
    p.llm._record("news", None, "summarise", "groq", "groq-llama-8b", "llama", "ok", 200, 900, 1200, 300)
    app = create_app(p.settings, platform=p, start=False)
    with TestClient(app) as c:
        c.platform = p  # type: ignore[attr-defined]
        yield c


def test_probes_and_metrics(client: TestClient) -> None:
    assert client.get("/healthz").json()["status"] == "ok"
    ready = client.get("/readyz").json()
    assert ready["database"] is True and ready["scheduler"] is False
    m = client.get("/metrics").text
    for series in (
        "agent_executions_total",
        "llm_tokens_total",
        "agent_health",
        "database_up",
        "llm_provider_available",
        "notifications_total",
    ):
        assert series in m
    assert 'agent_executions_total{agent="finance",status="failed",trigger="schedule"}' in m


def test_dashboard_pages_render(client: TestClient) -> None:
    p = client.platform  # type: ignore[attr-defined]
    with p.db.session() as s:
        exec_id = s.scalar(select(Execution.id))
    for path in [
        "/",
        "/agents/news",
        "/agents/finance",
        f"/executions/{exec_id}",
        "/llm",
        "/notifications",
        "/schedule",
        "/data",
        "/data?q=agents",
    ]:
        r = client.get(path)
        assert r.status_code == 200, path
    assert "MONEY_API_URL" in client.get(f"/executions/{exec_id}").text  # failure is investigable
    llm = client.get("/llm").text
    assert "<svg" in llm and "groq" in llm and "Table view" in llm


def test_api_endpoints(client: TestClient) -> None:
    agents = client.get("/api/agents").json()
    assert {a["agent_id"] for a in agents} == {"news", "shopping", "finance", "reading"}
    assert client.get("/api/executions?agent=finance").json()[0]["status"] == "failed"
    assert client.get("/api/llm").json()["models"]
    assert client.get("/api/agents/nope/run").status_code == 405
    exec_id = client.get("/api/executions").json()[0]["id"]
    detail = client.get(f"/api/executions/{exec_id}").json()
    assert detail["ex"]["id"] == exec_id and detail["events"][0]["kind"] == "step"
    assert client.get("/api/search?q=test").json() == {"reading": [], "news": []}


def test_state_changes_require_same_origin(client: TestClient) -> None:
    assert (
        client.post(
            "/api/agents/news/pause", headers={"content-type": "application/x-www-form-urlencoded"}
        ).status_code
        == 403
    )
    assert client.post("/api/agents/news/pause", headers={"origin": "http://evil.example"}).status_code == 403
    ok = client.post(
        "/api/agents/news/pause",
        headers={"origin": "http://testserver", "accept": "text/html"},
        follow_redirects=False,
    )
    assert ok.status_code == 303 and ok.headers["location"] == "/agents/news"
    assert client.platform.health.agent("news").status == "paused"  # type: ignore[attr-defined]
    js = client.post("/api/agents/news/resume", json={})
    assert js.status_code == 200


def test_basic_auth_when_password_set(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make_platform(dashboard_password="s3cret")
    with TestClient(create_app(p.settings, platform=p, start=False)) as c:
        assert c.get("/healthz").status_code == 200  # liveness stays open for Docker
        assert c.get("/").status_code == 401
        assert c.get("/metrics").status_code == 401
        assert c.get("/", auth=("admin", "s3cret")).status_code == 200


def test_backup_restore_retention_export(make_platform, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    p = make_platform(money=False)
    p.runtime.run_sync("finance")
    with p.db.session() as s:
        old = Execution(
            agent_id="news", trigger="test", status="success", queued_at=utcnow() - timedelta(days=200)
        )
        s.add(old)
        s.flush()
        s.add(ExecutionEvent(execution_id=old.id, kind="step", name="x", ts=utcnow() - timedelta(days=200)))
        s.add(
            LLMCall(
                task="t",
                provider="p",
                model_id="m",
                model="m",
                status="ok",
                ts=utcnow() - timedelta(days=200),
            )
        )
        s.add(PortfolioSnapshot(total_value=1.0))
    backup = p.maintenance.backup()
    assert backup and backup.exists()
    removed = p.maintenance.retention()
    assert removed["executions"] == 1 and removed["llm_calls"] == 1
    files = {f.name for f in p.maintenance.export(tmp_path / "export")}
    assert "executions.jsonl" in files and "portfolio_snapshots.jsonl" not in files
    assert "portfolio_snapshots.jsonl" in {
        f.name for f in p.maintenance.export(tmp_path / "e2", include_private=True)
    }
    db_path = Path(p.settings.database_url.removeprefix("sqlite:///"))
    target = tmp_path / "restored.db"
    target.write_bytes(db_path.read_bytes())
    Maintenance.restore(backup, target)
    with sqlite3.connect(target) as c:
        assert c.execute("select count(*) from executions where agent_id='news'").fetchone()[0] == 1
    assert target.with_suffix(".pre-restore").exists()


def test_migrations_build_schema_with_fts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from alembic import command
    from alembic.config import Config

    import agentplat

    url = f"sqlite:///{tmp_path}/m.db"
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(agentplat.__file__).parent / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    with sqlite3.connect(tmp_path / "m.db") as c:
        tables = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
        assert {"executions", "news_articles", "reading_items", "reading_fts", "news_fts"} <= tables
        c.execute(
            "insert into reading_items (url, url_hash, title, source, kind, discovered_at, topics, signals, "
            "score, status, preview) values ('u','h','Embodied agents survey','arXiv','paper',"
            "'2026-12-06','[]','{}',1,'candidate','{}')"
        )
        assert c.execute("select rowid from reading_fts where reading_fts match 'embodied'").fetchall() == [
            (1,)
        ]
    command.downgrade(cfg, "base")
