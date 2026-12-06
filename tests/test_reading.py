"""Reading agent: ranking, exactly-one pick, no repeats, preview, feedback learning, backlog."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select

from agentplat.agents.reading.agent import ReadingConfig, apply_feedback, get_weights, score_item
from agentplat.db.models import Execution, Feedback, ReadingItem
from tests.conftest import FakeSlack, rss

CFG = ReadingConfig(topics=[{"name": "AI agents", "keywords": ["agent", "agents"], "weight": 1.5}])
W = {"topics": {}, "sources": {}}


def test_score_rewards_depth_signal_and_penalises_seo() -> None:
    paper = {
        "title": "Planning for LLM agents",
        "summary": "agents plan",
        "kind": "paper",
        "source": "arXiv",
        "signals": {"upvotes": 30},
    }
    blog = {
        "title": "Top 10 AI agent tools you need to know",
        "summary": "agents",
        "kind": "blog",
        "source": "x",
    }
    off = {"title": "Protein folding", "summary": "biology", "kind": "paper", "source": "arXiv"}
    assert score_item(paper, CFG, W)[0] > score_item(blog, CFG, W)[0]
    assert score_item(off, CFG, W) == (0.0, [])


def arxiv_feed(entries: list[tuple[str, str, str]]) -> str:
    published = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = "".join(
        f"<entry><id>http://arxiv.org/abs/{i}v1</id><title>{t}</title><summary>{s}</summary>"
        f"<published>{published}</published><author><name>A. Author</name></author>"
        f"<arxiv:comment xmlns:arxiv='http://arxiv.org/schemas/atom'>12 pages</arxiv:comment></entry>"
        for i, t, s in entries
    )
    return f"<feed xmlns='http://www.w3.org/2005/Atom'>{body}</feed>"


PAPERS = [
    ("2612.00001", "Multi-agent planning with tool use", "We study agents that plan with tools."),
    ("2612.00002", "A robot that folds laundry", "Embodied manipulation."),
    ("2612.00003", "Agentic web navigation benchmark", "Web agents evaluation for agents."),
]


def handler(r: httpx.Request) -> httpx.Response:
    url = str(r.url)
    if "export.arxiv.org" in url:
        return httpx.Response(200, text=arxiv_feed(PAPERS))
    if "huggingface.co/api/daily_papers" in url:
        return httpx.Response(
            200,
            json=[
                {
                    "paper": {
                        "id": "2612.00003",
                        "title": PAPERS[2][1],
                        "summary": PAPERS[2][2],
                        "upvotes": 50,
                        "authors": [{"name": "B"}],
                        "publishedAt": datetime.now(UTC).isoformat(),
                    }
                }
            ],
        )
    if url.endswith(".xml") or "rss" in url or "index.xml" in url:
        return httpx.Response(200, text=rss([]))
    return httpx.Response(404)


def run(p):  # type: ignore[no-untyped-def]
    exec_id = p.runtime.run_sync("reading", "test", {})
    with p.db.session() as s:
        return s.get(Execution, exec_id)


def test_picks_exactly_one_with_preview_and_buttons(make_platform) -> None:  # type: ignore[no-untyped-def]
    slack = FakeSlack()
    p = make_platform(http=handler, slack=slack)
    ex = run(p)
    assert ex.status == "success", ex.error
    assert len(slack.messages) == 1 and slack.messages[0]["channel"] == "C_READING"
    blob = json.dumps(slack.messages[0]["blocks"])
    assert "Agentic web navigation" in blob  # HF upvotes merged into the arXiv record
    assert "Because." in blob and "advanced" in blob and "~60 min" in blob
    assert all(a in blob for a in ("reading_done", "reading_save", "reading_dismiss"))
    with p.db.session() as s:
        rec = list(s.scalars(select(ReadingItem).where(ReadingItem.status == "recommended")))
    assert len(rec) == 1 and rec[0].signals["upvotes"] == 50


def test_same_day_rerun_resends_same_item_without_new_llm_call(make_platform) -> None:  # type: ignore[no-untyped-def]
    slack = FakeSlack()
    p = make_platform(http=handler, slack=slack)
    run(p)
    ex2 = run(p)
    assert ex2.llm_calls == 0
    assert slack.messages[0]["text"] == slack.messages[1]["text"]


def test_feedback_is_idempotent_and_shifts_weights(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make_platform(http=handler, slack=FakeSlack())
    run(p)
    with p.db.session() as s:
        item = s.scalar(select(ReadingItem).where(ReadingItem.status == "recommended"))
    apply_feedback(p, item.id, "dismiss", "U_ME")
    apply_feedback(p, item.id, "dismiss", "U_ME")  # double click
    w = get_weights(p)
    assert w["topics"]["AI agents"] == 0.8 and w["sources"][item.source] == 0.8
    with p.db.session() as s:
        assert len(list(s.scalars(select(Feedback)))) == 1
        assert s.get(ReadingItem, item.id).status == "dismissed"


def test_previously_recommended_items_are_not_repeated(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make_platform(http=handler, slack=FakeSlack())
    first = run(p).output["item_id"]
    with p.db.session() as s:
        s.get(ReadingItem, first).recommended_on = datetime.now(UTC).date() - timedelta(days=1)
    apply_feedback(p, first, "done", "U_ME")
    second = run(p).output["item_id"]
    assert second != first


def test_backlog_used_when_nothing_new(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make_platform(http=handler, slack=FakeSlack())
    first = run(p).output["item_id"]
    apply_feedback(p, first, "save", "U_ME")
    with p.db.session() as s:
        s.get(ReadingItem, first).recommended_on = None
        for it in s.scalars(select(ReadingItem).where(ReadingItem.status == "candidate")):
            it.status = "dismissed"
    ex = run(p)
    assert ex.output["item_id"] == first and ex.output["backlog"] is True
