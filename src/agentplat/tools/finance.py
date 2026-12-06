"""Finance tools. Read-only by construction: only GET requests, no write endpoints exist.

* ``money_portfolio`` - the Money app's token-scoped ``/api/agent/portfolio``.
* ``market_quote`` - Yahoo Finance chart API (delayed quotes; labelled as such).
* ``company_news`` - Yahoo Finance headline RSS for a ticker (public).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from agentplat.core.errors import FetchError, SourceUnavailable
from agentplat.core.tools import tool
from agentplat.tools.feeds import parse_feed

if TYPE_CHECKING:
    from agentplat.core.agent import AgentContext


@tool("money_portfolio", "Read-only portfolio feed from the Money app", private=True)
def money_portfolio(ctx: AgentContext) -> dict[str, Any]:
    s = ctx.platform.settings
    if not s.money_api_url or not s.money_api_token:
        raise SourceUnavailable("MONEY_API_URL / MONEY_API_TOKEN not configured")
    try:
        res = ctx.platform.http.get(
            s.money_api_url.rstrip("/") + "/api/agent/portfolio",
            ctx=ctx,
            tool="money",
            headers={"Authorization": f"Bearer {s.money_api_token.get_secret_value()}"},
            attempts=2,
        )
    except FetchError as e:
        raise SourceUnavailable(f"Money app unreachable: {e}") from e
    data = res.json()
    if "mf" not in data:
        raise SourceUnavailable("Money app returned an unexpected payload")
    return data


@tool("market_quote", "Delayed quote for a ticker from Yahoo Finance's chart API")
def market_quote(ctx: AgentContext, symbol: str) -> dict[str, Any]:
    res = ctx.platform.http.get(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
        ctx=ctx,
        tool="yahoo",
        params={"range": "5d", "interval": "1d"},
    )
    result = (res.json().get("chart", {}).get("result") or [None])[0]
    meta = (result or {}).get("meta") or {}
    price = meta.get("regularMarketPrice")
    if price is None:
        raise FetchError(f"no price for {symbol}")
    closes = [c for c in ((result.get("indicators", {}).get("quote") or [{}])[0].get("close") or []) if c]
    prev = closes[-2] if len(closes) >= 2 else meta.get("chartPreviousClose")
    t = meta.get("regularMarketTime")
    return {
        "symbol": symbol,
        "price": price,
        "previous_close": prev,
        "currency": meta.get("currency"),
        "market_time": datetime.fromtimestamp(t, UTC).isoformat() if t else None,
        "exchange": meta.get("exchangeName"),
        "freshness": "delayed",
        "source": "Yahoo Finance",
    }


@tool("company_news", "Recent headlines for a ticker (Yahoo Finance RSS)")
def company_news(ctx: AgentContext, symbol: str) -> list[dict[str, Any]]:
    url = "https://feeds.finance.yahoo.com/rss/2.0/headline"
    res = ctx.platform.http.get(
        url, ctx=ctx, tool="yahoo_news", params={"s": symbol, "region": "US", "lang": "en-US"}
    )
    return parse_feed(res.text, url, f"Yahoo Finance ({symbol})")
