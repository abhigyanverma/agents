"""FastAPI app: health probes, metrics, JSON API and the admin dashboard.

Bind address defaults to 127.0.0.1. Set DASHBOARD_PASSWORD to require HTTP
Basic auth on everything except /healthz. State-changing POSTs also require
a same-origin Origin/Referer header (CSRF protection for the form buttons).
"""

from __future__ import annotations

import secrets
from collections import defaultdict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel
from sqlalchemy import desc, func, select, text

from agentplat import __version__
from agentplat.core.platform import Platform
from agentplat.db import models as M
from agentplat.settings import Settings, get_settings

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
PROVIDER_ORDER = ["groq", "gemini", "openrouter", "cloudflare"]  # fixed categorical slots 1-4
security = HTTPBasic(auto_error=False)


def create_app(
    settings: Settings | None = None, platform: Platform | None = None, start: bool = True
) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        p = platform or Platform(settings)
        app.state.platform = p
        if start:
            p.start()
        yield
        if start:
            p.stop()

    app = FastAPI(
        title="agentplat", version=__version__, lifespan=lifespan, docs_url="/api/docs", redoc_url=None
    )

    def auth(request: Request, creds: HTTPBasicCredentials | None = Depends(security)) -> None:
        pw = settings.dashboard_password
        if pw is None:
            return
        ok = (
            creds is not None
            and secrets.compare_digest(creds.username, settings.dashboard_user)
            and secrets.compare_digest(creds.password, pw.get_secret_value())
        )
        if not ok:
            raise HTTPException(401, "authentication required", headers={"WWW-Authenticate": "Basic"})

    def same_origin(request: Request) -> None:
        src = request.headers.get("origin") or request.headers.get("referer")
        if not src:
            if request.headers.get("content-type", "").startswith("application/json"):
                return  # API clients (curl) - covered by basic auth
            raise HTTPException(403, "missing Origin")
        if urlsplit(src).netloc != request.headers.get("host"):
            raise HTTPException(403, "cross-origin request blocked")

    def plat(request: Request) -> Platform:
        return request.app.state.platform

    guarded = [Depends(auth)]

    # ------------------------------------------------------------------ probes
    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/readyz", dependencies=guarded)
    def readyz(p: Platform = Depends(plat)) -> JSONResponse:
        st = p.health.platform_status()
        return JSONResponse(_jsonable(st), status_code=200 if st["database"] else 503)

    @app.get("/metrics", dependencies=guarded, include_in_schema=False)
    def metrics(p: Platform = Depends(plat)) -> Response:
        p.health.platform_status()  # refresh gauges
        return Response(generate_latest(p.metrics.registry), media_type=CONTENT_TYPE_LATEST)

    # ------------------------------------------------------------------ JSON API
    @app.get("/api/agents", dependencies=guarded)
    def api_agents(p: Platform = Depends(plat)) -> list[dict[str, Any]]:
        return [_agent_row(p, h) for h in p.health.all()]

    @app.post("/api/agents/{agent_id}/{action}", dependencies=[*guarded, Depends(same_origin)])
    def api_action(
        agent_id: str, action: str, request: Request, p: Platform = Depends(plat), mode: str | None = None
    ) -> Response:
        if agent_id not in p.registry.ids():
            raise HTTPException(404, "unknown agent")
        result: dict[str, Any] = {"agent_id": agent_id, "action": action}
        if action == "pause":
            p.set_paused(agent_id, True, note="paused from dashboard")
        elif action == "resume":
            p.set_paused(agent_id, False)
        elif action == "disable":
            p.set_disabled(agent_id, True)
        elif action == "enable":
            p.set_disabled(agent_id, False)
        elif action == "run":
            exec_id, _, msg = p.runtime.submit(agent_id, "api", {"mode": mode} if mode else {})
            if not exec_id:
                raise HTTPException(409, msg)
            result["execution_id"] = exec_id
        else:
            raise HTTPException(400, "unknown action")
        if "text/html" in request.headers.get("accept", ""):
            target = (
                f"/executions/{result['execution_id']}" if "execution_id" in result else f"/agents/{agent_id}"
            )
            return RedirectResponse(target, status_code=303)
        return JSONResponse(result)

    @app.get("/api/executions", dependencies=guarded)
    def api_executions(
        agent: str | None = None, status: str | None = None, limit: int = 50, p: Platform = Depends(plat)
    ) -> list[dict[str, Any]]:
        with p.db.session() as s:
            q = select(M.Execution).order_by(desc(M.Execution.queued_at)).limit(min(limit, 500))
            if agent:
                q = q.where(M.Execution.agent_id == agent)
            if status:
                q = q.where(M.Execution.status == status)
            return [_row(e, exclude={"traceback"}) for e in s.scalars(q)]

    @app.get("/api/executions/{exec_id}", dependencies=guarded)
    def api_execution(exec_id: str, p: Platform = Depends(plat)) -> dict[str, Any]:
        return _jsonable(_execution_bundle(p, exec_id))

    @app.get("/api/llm", dependencies=guarded)
    def api_llm(p: Platform = Depends(plat)) -> dict[str, Any]:
        return _jsonable({"models": p.llm.status(), "daily": _llm_daily(p, 14)})

    @app.get("/api/schedule", dependencies=guarded)
    def api_schedule(p: Platform = Depends(plat)) -> list[dict[str, Any]]:
        return _jsonable(p.scheduler.upcoming() if p.scheduler else [])

    @app.get("/api/notifications", dependencies=guarded)
    def api_notifications(limit: int = 50, p: Platform = Depends(plat)) -> list[dict[str, Any]]:
        with p.db.session() as s:
            return [
                _row(n)
                for n in s.scalars(
                    select(M.Notification).order_by(desc(M.Notification.ts)).limit(min(limit, 500))
                )
            ]

    class WatchIn(BaseModel):
        text: str

    @app.get("/api/watchlist", dependencies=guarded)
    def api_watchlist(p: Platform = Depends(plat)) -> list[dict[str, Any]]:
        with p.db.session() as s:
            return [_row(x) for x in s.scalars(select(M.Product).where(M.Product.active.is_(True)))]

    @app.post("/api/watchlist", dependencies=[*guarded, Depends(same_origin)])
    def api_watch(body: WatchIn, p: Platform = Depends(plat)) -> dict[str, str]:
        from agentplat.notify.commands import add_watch

        reply = add_watch(p, "dashboard", body.text)  # dashboard auth already applied
        return {"message": reply.text}

    @app.get("/api/search", dependencies=guarded)
    def api_search(q: str, p: Platform = Depends(plat)) -> dict[str, Any]:
        return _jsonable(_search(p, q))

    # ------------------------------------------------------------------ dashboard
    def page(name: str) -> Callable[..., HTMLResponse]:
        def render(request: Request, **ctx: Any) -> HTMLResponse:
            return TEMPLATES.TemplateResponse(request, name, {"version": __version__, "nav": name, **ctx})

        return render

    @app.get("/", response_class=HTMLResponse, dependencies=guarded)
    def dash_index(request: Request, p: Platform = Depends(plat)) -> HTMLResponse:
        status = p.health.platform_status()
        agents = [_agent_row(p, h) for h in p.health.all()]
        with p.db.session() as s:
            recent = list(s.scalars(select(M.Execution).order_by(desc(M.Execution.queued_at)).limit(15)))
            day = datetime.now(UTC) - timedelta(days=1)
            runs_24h = (
                s.scalar(select(func.count()).select_from(M.Execution).where(M.Execution.queued_at >= day))
                or 0
            )
            fails_24h = (
                s.scalar(
                    select(func.count())
                    .select_from(M.Execution)
                    .where(M.Execution.queued_at >= day, M.Execution.status == "failed")
                )
                or 0
            )
            tokens_24h = (
                s.scalar(
                    select(func.coalesce(func.sum(M.LLMCall.tokens_in + M.LLMCall.tokens_out), 0)).where(
                        M.LLMCall.ts >= day
                    )
                )
                or 0
            )
            notes_24h = (
                s.scalar(
                    select(func.count())
                    .select_from(M.Notification)
                    .where(M.Notification.ts >= day, M.Notification.status.in_(("sent", "dry_run")))
                )
                or 0
            )
        return page("index.html")(
            request,
            status=status,
            agents=agents,
            recent=recent,
            stats={"runs": runs_24h, "fails": fails_24h, "tokens": tokens_24h, "notes": notes_24h},
            upcoming=(p.scheduler.upcoming()[:8] if p.scheduler else []),
        )

    @app.get("/agents/{agent_id}", response_class=HTMLResponse, dependencies=guarded)
    def dash_agent(agent_id: str, request: Request, p: Platform = Depends(plat)) -> HTMLResponse:
        spec = p.registry.snapshot.specs.get(agent_id)
        if not spec:
            raise HTTPException(404, "unknown agent")
        with p.db.session() as s:
            execs = list(
                s.scalars(
                    select(M.Execution)
                    .where(M.Execution.agent_id == agent_id)
                    .order_by(desc(M.Execution.queued_at))
                    .limit(50)
                )
            )
        import yaml

        return page("agent.html")(
            request,
            spec=spec,
            row=_agent_row(p, p.health.refresh(agent_id)),
            execs=execs,
            config_yaml=yaml.safe_dump(spec.model_dump(), sort_keys=False, allow_unicode=True),
            schedule=[
                j for j in (p.scheduler.upcoming() if p.scheduler else []) if j["agent_id"] == agent_id
            ],
        )

    @app.get("/executions/{exec_id}", response_class=HTMLResponse, dependencies=guarded)
    def dash_execution(exec_id: str, request: Request, p: Platform = Depends(plat)) -> HTMLResponse:
        return page("execution.html")(request, **_execution_bundle(p, exec_id))

    @app.get("/llm", response_class=HTMLResponse, dependencies=guarded)
    def dash_llm(request: Request, p: Platform = Depends(plat)) -> HTMLResponse:
        daily = _llm_daily(p, 14)
        with p.db.session() as s:
            calls = list(s.scalars(select(M.LLMCall).order_by(desc(M.LLMCall.ts)).limit(40)))
            since = datetime.now(UTC) - timedelta(days=7)
            fail_rows = s.execute(
                select(M.LLMCall.model_id, M.LLMCall.status, func.count())
                .where(M.LLMCall.ts >= since)
                .group_by(M.LLMCall.model_id, M.LLMCall.status)
            ).all()
        rates: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for mid, st, n in fail_rows:
            rates[mid][st] += n
        return page("llm.html")(
            request,
            models=p.llm.status(),
            chart=_chart(daily),
            calls=calls,
            rates={k: dict(v) for k, v in rates.items()},
        )

    @app.get("/notifications", response_class=HTMLResponse, dependencies=guarded)
    def dash_notifications(request: Request, p: Platform = Depends(plat)) -> HTMLResponse:
        with p.db.session() as s:
            notes = list(s.scalars(select(M.Notification).order_by(desc(M.Notification.ts)).limit(100)))
        return page("notifications.html")(request, notes=notes, slack_live=p.notifier.live)

    @app.get("/schedule", response_class=HTMLResponse, dependencies=guarded)
    def dash_schedule(request: Request, p: Platform = Depends(plat)) -> HTMLResponse:
        return page("schedule.html")(
            request, jobs=p.scheduler.upcoming() if p.scheduler else [], scheduler_on=p.scheduler is not None
        )

    @app.get("/data", response_class=HTMLResponse, dependencies=guarded)
    def dash_data(request: Request, q: str | None = None, p: Platform = Depends(plat)) -> HTMLResponse:
        with p.db.session() as s:
            products = list(s.scalars(select(M.Product).where(M.Product.active.is_(True))))
            reading = list(
                s.scalars(
                    select(M.ReadingItem)
                    .where(M.ReadingItem.status != "candidate")
                    .order_by(desc(M.ReadingItem.recommended_on))
                    .limit(30)
                )
            )
            clusters = list(
                s.scalars(
                    select(M.NewsCluster)
                    .where(M.NewsCluster.reported_at.isnot(None))
                    .order_by(desc(M.NewsCluster.reported_at))
                    .limit(30)
                )
            )
            snaps = list(
                s.scalars(select(M.PortfolioSnapshot).order_by(desc(M.PortfolioSnapshot.ts)).limit(10))
            )
        return page("data.html")(
            request,
            products=products,
            reading=reading,
            clusters=clusters,
            snaps=snaps,
            q=q,
            results=_search(p, q) if q else None,
            tools=p.tools.all(),
        )

    return app


# ============================================================================ helpers


def _agent_row(p: Platform, h: Any) -> dict[str, Any]:
    spec = p.registry.snapshot.specs.get(h.agent_id)
    nxt = p.scheduler.next_run(h.agent_id) if p.scheduler else None
    return {
        **h.as_dict(),
        "name": spec.name if spec else h.agent_id,
        "objective": spec.objective if spec else "",
        "next_run": nxt,
        "schedules": [s.cron for s in spec.schedules] if spec else [],
        "tools": spec.tools if spec else [],
    }


def _row(obj: Any, exclude: set[str] | None = None) -> dict[str, Any]:
    return _jsonable(
        {c.key: getattr(obj, c.key) for c in obj.__table__.columns if c.key not in (exclude or set())}
    )


def _jsonable(v: Any) -> Any:
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, list | tuple):
        return [_jsonable(x) for x in v]
    if isinstance(v, datetime):
        return v.isoformat()
    if hasattr(v, "isoformat"):
        return v.isoformat()
    if hasattr(v, "__table__"):  # ORM row
        return _jsonable(_row(v))
    return v


def _execution_bundle(p: Platform, exec_id: str) -> dict[str, Any]:
    with p.db.session() as s:
        ex = s.get(M.Execution, exec_id)
        if not ex:
            raise HTTPException(404, "unknown execution")
        events = list(
            s.scalars(
                select(M.ExecutionEvent)
                .where(M.ExecutionEvent.execution_id == exec_id)
                .order_by(M.ExecutionEvent.id)
            )
        )
        calls = list(
            s.scalars(select(M.LLMCall).where(M.LLMCall.execution_id == exec_id).order_by(M.LLMCall.id))
        )
        notes = list(s.scalars(select(M.Notification).where(M.Notification.execution_id == exec_id)))
    return {
        "ex": ex,
        "events": events,
        "llm_calls": calls,
        "notes": notes,
        "execution": _row(ex),
        "event_rows": [_row(e) for e in events],
    }


def _llm_daily(p: Platform, days: int) -> list[dict[str, Any]]:
    since = (datetime.now(UTC) - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    with p.db.session() as s:
        rows = list(
            s.execute(
                select(M.LLMCall.ts, M.LLMCall.provider, M.LLMCall.tokens_in, M.LLMCall.tokens_out).where(
                    M.LLMCall.ts >= since, M.LLMCall.cached.is_(False)
                )
            )
        )
    agg: dict[str, dict[str, int]] = {}
    for i in range(days):
        agg[(since + timedelta(days=i)).strftime("%Y-%m-%d")] = defaultdict(int)
    for ts, provider, tin, tout in rows:
        key = ts.strftime("%Y-%m-%d")
        if key in agg:
            agg[key][provider] += (tin or 0) + (tout or 0)
    return [{"day": d, **v} for d, v in agg.items()]


def _chart(daily: list[dict[str, Any]]) -> dict[str, Any]:
    """Geometry for the stacked token bar chart (rendered as inline SVG in llm.html)."""
    providers = [pr for pr in PROVIDER_ORDER if any(d.get(pr) for d in daily)]
    providers += sorted({k for d in daily for k in d if k not in ("day", *PROVIDER_ORDER) and d.get(k)})
    totals = [sum(d.get(pr, 0) for pr in providers) for d in daily]
    peak = max(totals) if totals and max(totals) > 0 else 1
    nice = _nice_ceiling(peak)
    W, H, left, bottom, top = 720, 220, 48, 24, 10
    plot_h = H - bottom - top
    slot = (W - left) / max(len(daily), 1)
    bar_w = max(6, min(28, slot * 0.6))
    bars = []
    for i, d in enumerate(daily):
        x = left + i * slot + (slot - bar_w) / 2
        y = H - bottom
        segs = []
        for j, pr in enumerate(providers):
            v = d.get(pr, 0)
            if not v:
                continue
            h = v / nice * plot_h
            segs.append(
                {
                    "x": x,
                    "y": y - h,
                    "h": max(h - 2, 1),
                    "w": bar_w,
                    "slot": PROVIDER_ORDER.index(pr) + 1 if pr in PROVIDER_ORDER else 4 + j,
                    "provider": pr,
                    "value": v,
                }
            )
            y -= h
        bars.append(
            {
                "day": d["day"],
                "label": d["day"][5:],
                "x": x + bar_w / 2,
                "segs": segs,
                "total": totals[i],
                "top": bool(segs) and segs[-1],
            }
        )
    ticks = [{"v": nice * f, "y": H - bottom - plot_h * f} for f in (0, 0.5, 1)]
    return {
        "W": W,
        "H": H,
        "left": left,
        "bottom": bottom,
        "bars": bars,
        "ticks": ticks,
        "providers": providers,
        "daily": daily,
        "totals": totals,
        "empty": sum(totals) == 0,
        "slots": {pr: (PROVIDER_ORDER.index(pr) + 1 if pr in PROVIDER_ORDER else 4) for pr in providers},
    }


def _nice_ceiling(v: float) -> float:
    import math

    exp = 10 ** math.floor(math.log10(v))
    for m in (1, 2, 2.5, 5, 10):
        if v <= m * exp:
            return m * exp
    return 10 * exp


def _search(p: Platform, q: str) -> dict[str, list[dict[str, Any]]]:
    """Full-text search over reading items and news (FTS5 on SQLite, LIKE elsewhere)."""
    q = q.strip()[:200]
    if not q:
        return {"reading": [], "news": []}
    out: dict[str, list[dict[str, Any]]] = {"reading": [], "news": []}
    with p.db.session() as s:
        if p.db.is_sqlite:
            match = " ".join(f'"{t}"' for t in q.replace('"', " ").split())
            try:
                out["reading"] = [
                    dict(r._mapping)
                    for r in s.execute(
                        text(
                            "SELECT r.id, r.title, r.url, r.source, r.status FROM reading_fts f "
                            "JOIN reading_items r ON r.id = f.rowid WHERE reading_fts MATCH :q ORDER BY rank LIMIT 20"
                        ),
                        {"q": match},
                    )
                ]
                out["news"] = [
                    dict(r._mapping)
                    for r in s.execute(
                        text(
                            "SELECT a.id, a.title, a.url, a.source, a.topic FROM news_fts f "
                            "JOIN news_articles a ON a.id = f.rowid WHERE news_fts MATCH :q ORDER BY rank LIMIT 20"
                        ),
                        {"q": match},
                    )
                ]
                return out
            except Exception:  # FTS tables missing (create_all in tests) -> LIKE fallback
                s.rollback()
        like = f"%{q}%"
        out["reading"] = [
            {"id": r.id, "title": r.title, "url": r.url, "source": r.source, "status": r.status}
            for r in s.scalars(select(M.ReadingItem).where(M.ReadingItem.title.ilike(like)).limit(20))
        ]
        out["news"] = [
            {"id": a.id, "title": a.title, "url": a.url, "source": a.source, "topic": a.topic}
            for a in s.scalars(select(M.NewsArticle).where(M.NewsArticle.title.ilike(like)).limit(20))
        ]
    return out
