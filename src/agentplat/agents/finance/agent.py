"""Personal Finance & Portfolio Monitoring agent.

Privacy model (see docs/architecture.md#finance):

* Reads the Money app's read-only feed; never writes anywhere but its own snapshot table.
* **No LLM.** Every figure is computed locally and rendered from templates, so no
  financial data leaves the machine except the Slack message itself.
* ``show_amounts: false`` (default) keeps rupee amounts out of Slack: messages
  show percentages and weights; amounts stay in the local dashboard.
* Never fabricates: a missing NAV/quote is shown as unavailable, and if the
  feed is down the run fails loudly instead of reporting stale numbers as new.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select

from agentplat.core.agent import Agent, AgentContext, AgentOutput, RunParams
from agentplat.core.errors import FetchBlocked, FetchError
from agentplat.db.models import PortfolioSnapshot, utcnow
from agentplat.notify import blocks as B


class Watch(BaseModel):
    symbol: str
    name: str | None = None
    alert_move_pct: float = 5.0


class FinanceConfig(BaseModel):
    show_amounts: bool = False
    concentration_single_pct: float = 25.0
    concentration_category_pct: float = 50.0
    holding_move_alert_pct: float = 3.0
    portfolio_move_alert_pct: float = 2.0
    stale_nav_days: int = 4
    rsu_symbol: str = "CXM"
    rsu_label: str = "US equity (RSU)"
    watchlist: list[Watch] = Field(default_factory=list)
    news_symbols: list[str] = Field(default_factory=lambda: ["CXM"])
    news_max: int = 4
    news_lookback_hours: int = 48


class FinanceParams(RunParams):
    mode: Literal["daily", "weekly"] = "daily"


def parse_nav_date(s: str | None) -> datetime | None:
    if not s:
        return None
    for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def build_snapshot(feed: dict[str, Any], rsu_label: str) -> dict[str, Any]:
    """Pure: Money feed -> snapshot figures. Missing values stay None (never estimated)."""
    mf = feed.get("mf") or {}
    totals = mf.get("totals") or {}
    mf_value = totals.get("current")
    holdings = []
    for h in mf.get("holdings") or []:
        holdings.append(
            {
                "name": h["name"],
                "category": h.get("category") or "Other",
                "value": h.get("current"),
                "invested": h.get("invested"),
                "nav": h.get("nav"),
                "nav_date": h.get("navDate"),
                "units": h.get("units"),
                "xirr": h.get("xirr"),
                "kind": "mf",
            }
        )
    rsu = feed.get("rsu")
    rsu_value = rsu.get("valueInr") if rsu else None
    if rsu and rsu.get("units"):
        holdings.append(
            {
                "name": f"{rsu.get('symbol', 'RSU')} shares",
                "category": rsu_label,
                "value": rsu_value,
                "invested": rsu.get("basisInr"),
                "nav": rsu.get("price"),
                "nav_date": rsu.get("priceTime"),
                "units": rsu.get("units"),
                "xirr": None,
                "kind": "rsu",
            }
        )
    values = [h["value"] for h in holdings if h["value"] is not None]
    total = sum(values) if values else None
    invested_parts = [
        x for x in (totals.get("invested"), rsu.get("basisInr") if rsu else None) if x is not None
    ]
    allocation: dict[str, float] = {}
    for h in holdings:
        if h["value"] is not None:
            allocation[h["category"]] = allocation.get(h["category"], 0) + h["value"]
    for h in holdings:
        h["weight"] = (h["value"] / total) if total and h["value"] is not None else None
    return {
        "as_of": mf.get("navDate"),
        "total": total,
        "invested": sum(invested_parts) if invested_parts else None,
        "mf_value": mf_value,
        "rsu_value": rsu_value,
        "holdings": holdings,
        "allocation": {k: v / total for k, v in allocation.items()} if total else {},
        "mf_xirr": totals.get("xirr"),
        "monthly_sip": totals.get("monthlySip"),
        "pending_sips": (mf.get("pendingSips") or {}).get("count", 0),
        "rsu_price": rsu.get("price") if rsu else None,
        "rsu_prev_close": rsu.get("previousClose") if rsu else None,
        "rsu_price_time": rsu.get("priceTime") if rsu else None,
        "usdinr": rsu.get("usdinr") if rsu else None,
        "generated_at": feed.get("generatedAt"),
    }


def analyse(cur: dict[str, Any], prev: dict[str, Any] | None, cfg: FinanceConfig) -> dict[str, Any]:
    """Pure: changes vs previous snapshot, concentration and staleness flags."""
    out: dict[str, Any] = {"movers": [], "concentration": [], "changes": [], "flags": []}
    if prev and prev.get("total") and cur.get("total"):
        out["total_change_pct"] = cur["total"] / prev["total"] - 1
    prev_h = {h["name"]: h for h in (prev or {}).get("holdings", [])}
    for h in cur["holdings"]:
        p = prev_h.get(h["name"])
        if not p:
            if prev:
                out["changes"].append(f"New holding: {h['name']}")
            continue
        if h.get("nav") and p.get("nav") and h.get("nav_date") != p.get("nav_date"):
            move = h["nav"] / p["nav"] - 1
            if abs(move) * 100 >= cfg.holding_move_alert_pct:
                out["movers"].append({"name": h["name"], "move": move, "weight": h.get("weight")})
        if h.get("units") and p.get("units") and abs(h["units"] - p["units"]) / p["units"] > 0.001:
            verb = "added to" if h["units"] > p["units"] else "reduced"
            out["changes"].append(f"Units {verb}: {h['name']} ({(h['units'] / p['units'] - 1) * 100:+.1f}%)")
    for name in set(prev_h) - {h["name"] for h in cur["holdings"]}:
        out["changes"].append(f"Holding exited: {name}")
    for h in cur["holdings"]:
        if h.get("weight") and h["weight"] * 100 >= cfg.concentration_single_pct:
            out["concentration"].append(f"{h['name']} is {h['weight'] * 100:.0f}% of the portfolio")
    for cat, w in cur["allocation"].items():
        if w * 100 >= cfg.concentration_category_pct:
            out["concentration"].append(f"{cat} is {w * 100:.0f}% of the portfolio")
    nav_dt = parse_nav_date(cur.get("as_of"))
    if nav_dt and datetime.now(UTC) - nav_dt > timedelta(days=cfg.stale_nav_days):
        out["flags"].append(f"MF NAVs are from {cur['as_of']} — the Money app may not have refreshed")
    if cur.get("pending_sips"):
        out["flags"].append(f"{cur['pending_sips']} SIP instalment(s) due but not yet imported into Money")
    out["movers"].sort(key=lambda m: abs(m["move"]), reverse=True)
    return out


class FinanceAgent(Agent[FinanceConfig]):
    config_model = FinanceConfig
    params_model = FinanceParams

    def run(self, ctx: AgentContext, params: FinanceParams) -> AgentOutput:
        cfg = self.config
        feed = ctx.tool("money_portfolio")()  # SourceUnavailable propagates: fail loudly, never guess
        snap = build_snapshot(feed, cfg.rsu_label)
        lookback = timedelta(days=7 if params.mode == "weekly" else 1)
        with ctx.db() as s:
            prev_row = s.scalar(
                select(PortfolioSnapshot)
                .where(PortfolioSnapshot.ts <= utcnow() - lookback + timedelta(hours=6))
                .order_by(PortfolioSnapshot.ts.desc())
                .limit(1)
            )
            prev = None
            if prev_row:
                prev = {"total": prev_row.total_value, "holdings": prev_row.holdings, "as_of": prev_row.as_of}
        analysis = analyse(snap, prev, cfg)
        ctx.count("discovered", len(snap["holdings"]))

        market = self._market(ctx, snap)
        news = self._news(ctx)
        with ctx.db() as s:
            s.add(
                PortfolioSnapshot(
                    as_of=snap["as_of"],
                    total_value=snap["total"],
                    invested=snap["invested"],
                    mf_value=snap["mf_value"],
                    rsu_value=snap["rsu_value"],
                    holdings=snap["holdings"],
                    allocation=snap["allocation"],
                    analysis={**analysis, "market": market},
                )
            )

        title = "Weekly portfolio review" if params.mode == "weekly" else "Portfolio"
        ctx.notify(
            "digest",
            f"{title} summary",
            self._blocks(title, snap, analysis, market, news, prev is None),
            kind="digest",
            dedupe_key=f"fin:{ctx.execution_id}",
        )
        alerts = self._alerts(ctx, analysis, market)
        return AgentOutput(
            summary=f"{title}: {len(snap['holdings'])} holdings, {len(analysis['movers'])} movers, "
            f"{len(analysis['concentration'])} concentration flags, {alerts} alerts.",
            data={"holdings": len(snap["holdings"]), "as_of": snap["as_of"], "alerts": alerts},
        )

    # ------------------------------------------------------------------ market & news
    def _market(self, ctx: AgentContext, snap: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for w in self.config.watchlist:
            try:
                q = ctx.tool("market_quote")(symbol=w.symbol)
            except (FetchError, FetchBlocked) as e:
                out.append({"symbol": w.symbol, "name": w.name, "error": str(e)[:120]})
                continue
            move = (q["price"] / q["previous_close"] - 1) if q.get("previous_close") else None
            out.append(
                {
                    "symbol": w.symbol,
                    "name": w.name or w.symbol,
                    "price": q["price"],
                    "currency": q.get("currency"),
                    "move": move,
                    "time": q.get("market_time"),
                    "freshness": q.get("freshness"),
                    "alert_pct": w.alert_move_pct,
                }
            )
        return out

    def _news(self, ctx: AgentContext) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        horizon = utcnow() - timedelta(hours=self.config.news_lookback_hours)
        for sym in self.config.news_symbols:
            try:
                items = ctx.tool("company_news")(symbol=sym)
            except (FetchError, FetchBlocked):
                continue
            for it in items:
                if it.get("published") and it["published"] >= horizon:
                    out.append(
                        {"symbol": sym, "title": it["title"], "url": it["url"], "source": it["source"]}
                    )
        return out[: self.config.news_max]

    # ------------------------------------------------------------------ rendering
    def _amt(self, v: float | None) -> str:
        return B.money(v) if self.config.show_amounts else "hidden"

    def _blocks(
        self,
        title: str,
        snap: dict[str, Any],
        a: dict[str, Any],
        market: list[dict[str, Any]],
        news: list[dict[str, Any]],
        first_run: bool,
    ) -> list[dict[str, Any]]:
        cfg = self.config
        change = a.get("total_change_pct")
        pnl = (snap["total"] / snap["invested"] - 1) if snap.get("total") and snap.get("invested") else None
        rsu_w = next((h["weight"] for h in snap["holdings"] if h["kind"] == "rsu"), None)
        blocks: list[dict[str, Any]] = [
            B.header(f"💼 {title} · {datetime.now(UTC).astimezone():%a %d %b}"),
            B.fields(
                [
                    ("Value", self._amt(snap.get("total"))),
                    (
                        "Change since last",
                        B.pct(change) if change is not None else ("first snapshot" if first_run else "n/a"),
                    ),
                    ("Gain on cost", B.pct(pnl)),
                    ("MF XIRR", B.pct(snap.get("mf_xirr"), signed=False)),
                    ("RSU share of portfolio", B.pct(rsu_w, signed=False) if rsu_w is not None else "n/a"),
                    ("Monthly SIP", self._amt(snap.get("monthly_sip"))),
                ]
            ),
        ]
        alloc = sorted(snap["allocation"].items(), key=lambda kv: kv[1], reverse=True)[:6]
        if alloc:
            blocks.append(
                B.section("*Allocation*\n" + "\n".join(f"• {B.esc(k)}: {v * 100:.1f}%" for k, v in alloc))
            )
        if a["movers"]:
            blocks.append(
                B.section(
                    "*Notable moves*\n"
                    + "\n".join(f"• {B.esc(m['name'])}: {B.pct(m['move'])}" for m in a["movers"][:6])
                )
            )
        if a["concentration"]:
            blocks.append(
                B.section("*Concentration*\n" + "\n".join(f"• ⚠️ {B.esc(c)}" for c in a["concentration"]))
            )
        if a["changes"]:
            blocks.append(
                B.section("*Holding changes*\n" + "\n".join(f"• {B.esc(c)}" for c in a["changes"][:8]))
            )
        if market:
            lines = []
            for m in market:
                if m.get("error"):
                    lines.append(f"• {m['symbol']}: unavailable")
                else:
                    lines.append(
                        f"• {B.esc(m['name'])}: {m['price']:.2f} {m.get('currency') or ''} "
                        f"({B.pct(m['move'])})"
                    )
            blocks.append(B.section("*Market watch*\n" + "\n".join(lines)))
        if news:
            blocks.append(
                B.section(
                    "*Company news*\n"
                    + "\n".join(f"• {B.link(n['url'], n['title'])} _({B.esc(n['symbol'])})_" for n in news)
                )
            )
        if a["flags"]:
            blocks.append(B.section("\n".join(f"⚠️ {B.esc(f)}" for f in a["flags"])))
        stamps = [f"MF NAVs as of {snap.get('as_of') or 'unknown'} (end-of-day, historical)"]
        if snap.get("rsu_price_time"):
            stamps.append(
                f"{cfg.rsu_symbol} price at {snap['rsu_price_time'][:16].replace('T', ' ')} UTC (delayed)"
            )
        stamps.append("computed locally · no LLM")
        if not cfg.show_amounts:
            stamps.append("₹ amounts hidden (show_amounts: false)")
        blocks.append(B.context(" · ".join(stamps)))
        return blocks

    def _alerts(self, ctx: AgentContext, a: dict[str, Any], market: list[dict[str, Any]]) -> int:
        cfg = self.config
        n = 0
        today = f"{utcnow():%Y-%m-%d}"
        change = a.get("total_change_pct")
        if change is not None and abs(change) * 100 >= cfg.portfolio_move_alert_pct:
            n += 1
            ctx.notify(
                "alert",
                f"Portfolio moved {B.pct(change)}",
                [
                    B.section(f"📊 *Portfolio moved {B.pct(change)}* since the last snapshot."),
                    B.context("Computed locally from the Money app; see the daily summary for detail."),
                ],
                kind="alert",
                dedupe_key=f"fin:portfolio:{today}",
            )
        for m in market:
            if m.get("move") is not None and abs(m["move"]) * 100 >= m["alert_pct"]:
                n += 1
                ctx.notify(
                    "alert",
                    f"{m['symbol']} moved {B.pct(m['move'])}",
                    [
                        B.section(
                            f"📈 *{B.esc(m['name'])}* moved *{B.pct(m['move'])}* to {m['price']:.2f} "
                            f"{m.get('currency') or ''}"
                        ),
                        B.context(f"Delayed quote at {m.get('time') or 'unknown time'} · Yahoo Finance"),
                    ],
                    kind="alert",
                    dedupe_key=f"fin:quote:{m['symbol']}:{today}",
                )
        return n
