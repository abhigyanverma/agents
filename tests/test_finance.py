"""Finance agent: local-only analysis, privacy of amounts, no LLM, never fabricates."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select

from agentplat.agents.finance.agent import FinanceConfig, analyse, build_snapshot
from agentplat.db.models import Execution, LLMCall, PortfolioSnapshot
from tests.conftest import FakeSlack, rss

NAV_DATE = (datetime.now(UTC) - timedelta(days=1)).strftime("%d-%b-%Y")


def feed(nav_scale: float = 1.0, nav_date: str = NAV_DATE) -> dict:
    return {
        "generatedAt": "2026-12-06T03:00:00Z",
        "mf": {
            "navDate": nav_date,
            "lastTxnDate": "2026-12-01",
            "totals": {
                "invested": 1_000_000,
                "current": 1_300_000 * nav_scale,
                "xirr": 0.14,
                "monthlySip": 50000,
            },
            "allocation": {},
            "holdings": [
                {
                    "name": "Flexi Cap Fund",
                    "category": "Equity: Flexi Cap",
                    "units": 1000,
                    "invested": 600000,
                    "nav": 900 * nav_scale,
                    "navDate": nav_date,
                    "current": 900_000 * nav_scale,
                },
                {
                    "name": "Liquid Fund",
                    "category": "Debt: Liquid",
                    "units": 100,
                    "invested": 400000,
                    "nav": 4000.0,
                    "navDate": nav_date,
                    "current": 400_000.0,
                },
            ],
            "pendingSips": {"count": 0, "amount": 0},
        },
        "rsu": {
            "symbol": "CXM",
            "units": 1646,
            "basisInr": 1_100_000,
            "price": 6.43,
            "previousClose": 6.5,
            "priceTime": "2026-12-04T21:00:02Z",
            "usdinr": 84.0,
            "valueInr": 1646 * 6.43 * 84.0,
        },
    }


def test_build_snapshot_and_concentration() -> None:
    snap = build_snapshot(feed(), "US equity (RSU)")
    assert len(snap["holdings"]) == 3
    assert abs(sum(snap["allocation"].values()) - 1) < 1e-9
    a = analyse(snap, None, FinanceConfig())
    assert any("Flexi Cap Fund" in c for c in a["concentration"])


def test_missing_values_stay_missing() -> None:
    f = feed()
    f["rsu"]["price"] = None
    f["rsu"]["valueInr"] = None
    snap = build_snapshot(f, "RSU")
    rsu = next(h for h in snap["holdings"] if h["kind"] == "rsu")
    assert rsu["value"] is None and rsu["weight"] is None  # not estimated


def test_movers_and_staleness() -> None:
    cfg = FinanceConfig()
    prev = build_snapshot(feed(1.0, "01-Dec-2026"), "RSU")
    cur = build_snapshot(feed(1.05, "02-Dec-2026"), "RSU")
    a = analyse(cur, prev, cfg)
    assert a["movers"][0]["name"] == "Flexi Cap Fund" and round(a["movers"][0]["move"], 2) == 0.05
    stale = analyse(build_snapshot(feed(nav_date="01-Jan-2026"), "RSU"), None, cfg)
    assert any("may not have refreshed" in f for f in stale["flags"])


def money_handler(state: dict):  # type: ignore[no-untyped-def]
    def handler(r: httpx.Request) -> httpx.Response:
        url = str(r.url)
        if "money.internal" in url:
            if state.get("down"):
                return httpx.Response(503)
            assert r.headers["authorization"] == "Bearer money-test-token"
            return httpx.Response(200, json=state["feed"])
        if "finance.yahoo.com/v8" in url:
            return httpx.Response(
                200,
                json={
                    "chart": {
                        "result": [
                            {
                                "meta": {
                                    "regularMarketPrice": 100.0,
                                    "currency": "USD",
                                    "regularMarketTime": 1764900000,
                                },
                                "indicators": {"quote": [{"close": [99.0, 100.0]}]},
                            }
                        ]
                    }
                },
            )
        if "feeds.finance.yahoo.com" in url:
            return httpx.Response(
                200,
                text=rss(
                    [
                        {
                            "title": "Sprinklr reports Q3 results",
                            "link": "https://news.example/cxm",
                            "date": datetime.now(UTC).strftime("%a, %d %b %Y %H:%M:%S GMT"),
                        }
                    ]
                ),
            )
        return httpx.Response(404)

    return handler


def run(p):  # type: ignore[no-untyped-def]
    exec_id = p.runtime.run_sync("finance", "test", {"mode": "daily"})
    with p.db.session() as s:
        return s.get(Execution, exec_id)


def test_daily_summary_hides_amounts_and_uses_no_llm(make_platform) -> None:  # type: ignore[no-untyped-def]
    slack = FakeSlack()
    p = make_platform(http=money_handler({"feed": feed()}), slack=slack, money=True)
    ex = run(p)
    assert ex.status == "success", ex.error
    msg = slack.messages[0]
    blob = json.dumps(msg["blocks"], ensure_ascii=False)
    assert msg["channel"] == "C_FINANCE"
    assert not re.search(r"₹\s*[0-9]", blob) and "13,00,000" not in blob and "hidden" in blob
    assert "Allocation" in blob and "Sprinklr reports Q3 results" in blob
    assert "end-of-day, historical" in blob and "delayed" in blob and "no LLM" in blob
    with p.db.session() as s:
        assert s.scalar(select(LLMCall)) is None
        assert s.scalar(select(PortfolioSnapshot)).total_value is not None


def test_money_app_down_fails_loudly_without_message(make_platform) -> None:  # type: ignore[no-untyped-def]
    slack = FakeSlack()
    p = make_platform(http=money_handler({"down": True}), slack=slack, money=True)
    ex = run(p)
    assert ex.status == "failed" and ex.error_type == "SourceUnavailable"
    assert [m for m in slack.messages if m["channel"] == "C_FINANCE"] == []
    with p.db.session() as s:
        assert s.scalar(select(PortfolioSnapshot)) is None


def test_unconfigured_money_is_a_clear_failure(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make_platform(money=False)
    ex = run(p)
    assert ex.status == "failed" and "MONEY_API_URL" in ex.error


def test_quote_move_alert(make_platform) -> None:  # type: ignore[no-untyped-def]
    slack = FakeSlack()
    p = make_platform(http=money_handler({"feed": feed()}), slack=slack, money=True)
    run(p)
    # USD/INR alert threshold is 1%; mocked quote moved +1.01%
    assert any("moved" in m["text"] for m in slack.messages)
