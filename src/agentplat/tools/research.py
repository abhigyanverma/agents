"""Research sources: arXiv (official API) and Hugging Face daily papers.

Papers with Code was shut down in 2025 and redirects to Hugging Face Papers,
so HF daily papers is the community-signal source.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import feedparser

from agentplat.core.text import strip_html
from agentplat.core.tools import tool
from agentplat.tools.feeds import _entry_time

if TYPE_CHECKING:
    from agentplat.core.agent import AgentContext

_ARXIV_ID = re.compile(r"(\d{4}\.\d{4,5})(v\d+)?")
_PAGES = re.compile(r"(\d{1,3})\s*pages?", re.I)


def parse_arxiv(text: str) -> list[dict[str, Any]]:
    parsed = feedparser.parse(text)
    out = []
    for e in parsed.entries:
        m = _ARXIV_ID.search(e.get("id", ""))
        if not m:
            continue
        comment = e.get("arxiv_comment", "") or ""
        pages = _PAGES.search(comment)
        out.append(
            {
                "external_id": f"arxiv:{m.group(1)}",
                "url": f"https://arxiv.org/abs/{m.group(1)}",
                "title": strip_html(e.get("title"))[:500],
                "summary": strip_html(e.get("summary"), 4000),
                "authors": ", ".join(a.get("name", "") for a in e.get("authors", []))[:1000],
                "published": _entry_time(e),
                "source": "arXiv",
                "kind": "paper",
                "categories": [t.get("term") for t in e.get("tags", []) if t.get("term")],
                "signals": {
                    "pages": int(pages.group(1)) if pages else None,
                    "has_code": "github.com" in comment.lower(),
                },
            }
        )
    return out


@tool("arxiv_search", "Recent arXiv papers for categories/keywords via the official export API")
def arxiv_search(ctx: AgentContext, categories: list[str], max_results: int = 100) -> list[dict[str, Any]]:
    query = " OR ".join(f"cat:{c}" for c in categories)
    res = ctx.platform.http.get(
        "https://export.arxiv.org/api/query",
        ctx=ctx,
        tool="arxiv",
        params={
            "search_query": query,
            "sortBy": "submittedDate",
            "sortOrder": "descending",
            "max_results": str(max_results),
        },
    )
    return parse_arxiv(res.text)


@tool("hf_daily_papers", "Hugging Face daily papers (community-curated, with upvotes)")
def hf_daily_papers(ctx: AgentContext, limit: int = 50) -> list[dict[str, Any]]:
    res = ctx.platform.http.get(
        "https://huggingface.co/api/daily_papers", ctx=ctx, tool="hf_papers", params={"limit": str(limit)}
    )
    out: list[dict[str, Any]] = []
    for row in res.json():
        p = row.get("paper") or {}
        pid = p.get("id")
        if not pid:
            continue
        published = p.get("publishedAt") or row.get("publishedAt")
        out.append(
            {
                "external_id": f"arxiv:{pid}" if _ARXIV_ID.fullmatch(pid) else f"hf:{pid}",
                "url": f"https://arxiv.org/abs/{pid}"
                if _ARXIV_ID.fullmatch(pid)
                else f"https://huggingface.co/papers/{pid}",
                "title": strip_html(p.get("title") or row.get("title"))[:500],
                "summary": strip_html(p.get("summary") or row.get("summary"), 4000),
                "authors": ", ".join(a.get("name", "") for a in p.get("authors", []) if isinstance(a, dict))[
                    :1000
                ],
                "published": datetime.fromisoformat(published.replace("Z", "+00:00")) if published else None,
                "source": "Hugging Face Papers",
                "kind": "paper",
                "categories": [],
                "signals": {"upvotes": p.get("upvotes", 0), "comments": row.get("numComments", 0)},
            }
        )
    return out


def utc_now() -> datetime:
    return datetime.now(UTC)
