"""Feed tools: RSS/Atom, Hacker News, and (optional) Reddit via its official OAuth API."""

from __future__ import annotations

import calendar
import os
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import feedparser
import httpx

from agentplat.core.errors import FetchError
from agentplat.core.text import strip_html
from agentplat.core.tools import tool

if TYPE_CHECKING:
    from agentplat.core.agent import AgentContext


def _entry_time(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        t = entry.get(key)
        if t:
            return datetime.fromtimestamp(calendar.timegm(t), UTC)  # feedparser gives UTC
    return None


def parse_feed(text: str, feed_url: str, source: str | None = None) -> list[dict[str, Any]]:
    parsed = feedparser.parse(text)
    name = source or parsed.feed.get("title") or urlsplit(feed_url).hostname or feed_url
    items = []
    for e in parsed.entries:
        link = e.get("link")
        title = strip_html(e.get("title"))
        if not link or not title:
            continue
        summary = e.get("summary") or ""
        if not summary and e.get("content"):
            summary = e["content"][0].get("value", "")
        items.append(
            {
                "url": link,
                "title": title[:500],
                "summary": strip_html(summary, 2000),
                "published": _entry_time(e),
                "source": str(name)[:200],
                "feed": feed_url,
                "authors": ", ".join(a.get("name", "") for a in e.get("authors", []) if a.get("name"))[:1000],
                "content_length": len(strip_html(e["content"][0].get("value", "")))
                if e.get("content")
                else 0,
            }
        )
    return items


@tool("rss", "Fetch and parse an RSS/Atom feed into normalised items")
def rss(ctx: AgentContext, url: str, source: str | None = None) -> list[dict[str, Any]]:
    res = ctx.platform.http.get(url, ctx=ctx, tool="rss")
    return parse_feed(res.text, url, source)


@tool("hn_front_page", "Hacker News front page stories via the public Algolia API")
def hn_front_page(ctx: AgentContext, min_points: int = 100) -> list[dict[str, Any]]:
    res = ctx.platform.http.get(
        "https://hn.algolia.com/api/v1/search",
        ctx=ctx,
        tool="hn",
        params={"tags": "front_page", "hitsPerPage": "60"},
    )
    out = []
    for h in res.json().get("hits", []):
        if (h.get("points") or 0) < min_points:
            continue
        url = h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID')}"
        out.append(
            {
                "url": url,
                "title": h.get("title", "")[:500],
                "summary": "",
                "published": datetime.fromtimestamp(h["created_at_i"], UTC)
                if h.get("created_at_i")
                else None,
                "source": "Hacker News",
                "feed": "hn",
                "signals": {"points": h.get("points"), "comments": h.get("num_comments")},
            }
        )
    return out


_reddit_token: dict[str, Any] = {}


@tool("reddit_listing", "Recent posts from a subreddit via Reddit's official OAuth API (optional)")
def reddit_listing(ctx: AgentContext, subreddit: str, limit: int = 50) -> list[dict[str, Any]]:
    cid, secret = os.environ.get("REDDIT_CLIENT_ID"), os.environ.get("REDDIT_CLIENT_SECRET")
    if not cid or not secret:
        raise FetchError("Reddit source skipped: REDDIT_CLIENT_ID/SECRET not configured")
    if not _reddit_token or _reddit_token.get("exp", 0) < time.time() + 60:
        r = httpx.post(
            "https://www.reddit.com/api/v1/access_token",
            auth=(cid, secret),
            data={"grant_type": "client_credentials"},
            headers={"User-Agent": "agentplat/0.1 (personal deal watcher)"},
            timeout=15,
        )
        if r.status_code != 200:
            raise FetchError(f"Reddit OAuth failed ({r.status_code})", r.status_code)
        body = r.json()
        _reddit_token.update(token=body["access_token"], exp=time.time() + body.get("expires_in", 3600))
    res = ctx.platform.http.get(
        f"https://oauth.reddit.com/r/{subreddit}/new",
        ctx=ctx,
        tool="reddit",
        params={"limit": str(limit)},
        headers={
            "Authorization": f"Bearer {_reddit_token['token']}",
            "User-Agent": "agentplat/0.1 (personal deal watcher)",
        },
    )
    out = []
    for child in res.json().get("data", {}).get("children", []):
        d = child.get("data", {})
        out.append(
            {
                "url": d.get("url_overridden_by_dest") or f"https://www.reddit.com{d.get('permalink', '')}",
                "title": d.get("title", "")[:500],
                "summary": strip_html(d.get("selftext", ""), 1000),
                "published": datetime.fromtimestamp(d["created_utc"], UTC) if d.get("created_utc") else None,
                "source": f"r/{subreddit}",
                "feed": f"reddit:{subreddit}",
                "guid": d.get("name"),
            }
        )
    return out
