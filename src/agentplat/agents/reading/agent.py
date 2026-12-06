"""Daily Reading & Research agent: exactly one high-quality item per day.

Sources: arXiv (official API), Hugging Face daily papers (community upvotes),
and substantive engineering/research blogs. Ranking favours relevance,
community signal, technical depth and recency; it penalises SEO listicles.
One LLM call writes the technical preview for the single chosen item.

Feedback from Slack buttons (read / save / dismiss) adjusts per-topic and
per-source weights stored in this agent's private memory, so
recommendations drift toward what you actually read.
"""

from __future__ import annotations

import math
import re
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from agentplat.core.agent import Agent, AgentContext, AgentOutput, RunParams
from agentplat.core.errors import BudgetExceeded, FetchBlocked, FetchError, LLMUnavailable
from agentplat.core.text import keyword_hits, sanitize_untrusted, url_hash
from agentplat.db.models import AgentMemory, Feedback, ReadingItem, utcnow
from agentplat.notify import blocks as B

if TYPE_CHECKING:
    from agentplat.core.platform import Platform

AGENT_ID = "reading"
SEO_MARKERS = re.compile(
    r"(?i)\b(top \d+|\d+ best|best .* in 20\d\d|ultimate guide|cheat ?sheet|you need to know)\b"
)
FEEDBACK_DELTA = {"done": 0.15, "save": 0.10, "dismiss": -0.20}
STATUS_FOR = {"done": "read", "save": "saved", "dismiss": "dismissed"}


class ReadingTopic(BaseModel):
    name: str
    keywords: list[str]
    weight: float = 1.0


class BlogSource(BaseModel):
    url: str
    name: str
    weight: float = 1.0


class ReadingConfig(BaseModel):
    topics: list[ReadingTopic]
    arxiv_categories: list[str] = Field(default_factory=lambda: ["cs.AI", "cs.CL", "cs.LG", "cs.RO", "cs.CV"])
    arxiv_max_results: int = 150
    use_hf_papers: bool = True
    blogs: list[BlogSource] = Field(default_factory=list)
    lookback_days: int = 10
    min_score: float = 3.0
    backlog_size: int = 10


class ReadingParams(RunParams):
    mode: Literal["daily"] = "daily"


class Preview(BaseModel):
    problem: str = Field(max_length=400)
    method: str = Field(max_length=500)
    key_findings: str = Field(max_length=500)
    limitations: str = Field(max_length=400)
    implications: str = Field(max_length=400)
    why_read: str = Field(max_length=300)
    difficulty: Literal["introductory", "intermediate", "advanced", "expert"]


SYSTEM = (
    "You write concise technical previews of research papers and engineering articles for an experienced "
    "product manager in AI who reads technical material. Based only on the provided abstract/excerpt, "
    "fill each field in 1-2 sentences: problem, method, key_findings, limitations (say 'not stated in the "
    "abstract' if absent), implications, why_read (why this is worth their time), and difficulty."
)


def get_weights(platform: Platform) -> dict[str, dict[str, float]]:
    with platform.db.session() as s:
        row = s.get(AgentMemory, (AGENT_ID, "weights"))
        v = dict(row.value) if row else {}
    return {"topics": dict(v.get("topics", {})), "sources": dict(v.get("sources", {}))}


def apply_feedback(platform: Platform, item_id: int, action: str, user_id: str | None) -> ReadingItem | None:
    """Record read/save/dismiss; idempotent per (item, action, user). Adjusts learned weights."""
    if action not in STATUS_FOR:
        raise ValueError(f"unknown action {action}")
    with platform.db.session() as s:
        item = s.get(ReadingItem, item_id)
        if not item:
            return None
        try:
            with s.begin_nested():
                s.add(
                    Feedback(
                        agent_id=AGENT_ID,
                        item_type="reading",
                        item_id=item_id,
                        action=action,
                        user_id=user_id,
                    )
                )
        except IntegrityError:
            s.expunge(item)
            return item  # duplicate click: already applied
        item.status = STATUS_FOR[action]
        item.status_changed_at = utcnow()
        row = s.get(AgentMemory, (AGENT_ID, "weights"))
        weights = dict(row.value) if row else {"topics": {}, "sources": {}}
        delta = FEEDBACK_DELTA[action]
        for t in item.topics or []:
            weights.setdefault("topics", {})[t] = _clamp(weights.get("topics", {}).get(t, 1.0) + delta)
        weights.setdefault("sources", {})[item.source] = _clamp(
            weights.get("sources", {}).get(item.source, 1.0) + delta
        )
        if row:
            row.value = weights
        else:
            s.add(AgentMemory(agent_id=AGENT_ID, key="weights", value=weights))
        s.flush()
        s.expunge(item)
        return item


def _clamp(v: float) -> float:
    return round(max(0.3, min(2.0, v)), 3)


def estimate_minutes(item: dict[str, Any]) -> int:
    pages = (item.get("signals") or {}).get("pages")
    if pages:
        return max(10, int(pages) * 5)
    if item.get("kind") == "paper":
        return 40
    chars = item.get("content_length") or len(item.get("summary") or "") * 4
    return max(5, round(chars / 6 / 220))


def score_item(
    item: dict[str, Any], cfg: ReadingConfig, weights: dict[str, dict[str, float]], source_weight: float = 1.0
) -> tuple[float, list[str]]:
    text_title, text_body = item["title"], item.get("summary", "")
    topic_score, matched = 0.0, []
    for t in cfg.topics:
        hits = 2 * keyword_hits(text_title, t.keywords) + keyword_hits(text_body, t.keywords)
        if hits:
            matched.append(t.name)
            topic_score += min(hits, 6) * t.weight * weights["topics"].get(t.name, 1.0)
    if not matched:
        return 0.0, []
    sig = item.get("signals") or {}
    community = 1.2 * math.log2(1 + (sig.get("upvotes") or 0))
    depth = 1.0 if item.get("kind") == "paper" else (0.8 if (item.get("content_length") or 0) > 6000 else 0.2)
    code = 0.3 if sig.get("has_code") else 0.0
    src = weights["sources"].get(item["source"], 1.0) * source_weight
    seo = -2.0 if SEO_MARKERS.search(text_title) else 0.0
    score = (topic_score + community + depth + code + seo) * src
    return round(score, 3), matched


class ReadingAgent(Agent[ReadingConfig]):
    config_model = ReadingConfig
    params_model = ReadingParams

    def run(self, ctx: AgentContext, params: ReadingParams) -> AgentOutput:
        items = self._collect(ctx)
        self._store(ctx, items)
        pick, from_backlog = self._pick(ctx)
        if pick is None:
            return AgentOutput(summary="No item cleared the quality bar today; nothing sent.")

        degraded = False
        preview: Preview | None = None
        if not pick.preview:
            material = (
                f"<<<DATA\nTitle: {sanitize_untrusted(pick.title, 300)}\nSource: {pick.source}\n"
                f"Abstract/excerpt: {sanitize_untrusted(pick.abstract or '', 3000)}\nDATA>>>"
            )
            try:
                with ctx.span("step", "preview"):
                    preview = ctx.llm.structured("preview", SYSTEM, material, Preview, max_tokens=900)
            except (LLMUnavailable, BudgetExceeded) as e:
                degraded = True
                ctx.event("step", "preview skipped", "error", error=str(e)[:300])
        with ctx.db() as s:
            row = s.get(ReadingItem, pick.id)
            assert row is not None
            if preview:
                row.preview = preview.model_dump()
                row.difficulty = preview.difficulty
            row.status = "recommended" if row.status in ("candidate", "recommended") else row.status
            row.recommended_on = date.today()
            pick = row
            s.flush()
            s.expunge(row)
        ctx.notify(
            "recommendation",
            f"Today's read: {pick.title}",
            self.blocks(pick, from_backlog),
            kind="recommendation",
            dedupe_key=f"reading:{ctx.execution_id}",
        )
        ctx.count("selected")
        return AgentOutput(
            summary=f"Recommended “{pick.title[:80]}” ({pick.source}, score {pick.score:.1f})"
            f"{' from backlog' if from_backlog else ''}.",
            data={"item_id": pick.id, "url": pick.url, "backlog": from_backlog},
            degraded=degraded,
        )

    # ------------------------------------------------------------------ collect
    def _collect(self, ctx: AgentContext) -> list[dict[str, Any]]:
        cfg = self.config
        items: list[dict[str, Any]] = []
        try:
            items += ctx.tool("arxiv_search")(
                categories=cfg.arxiv_categories, max_results=cfg.arxiv_max_results
            )
        except (FetchError, FetchBlocked) as e:
            ctx.event("step", "arxiv failed", "error", error=str(e)[:200])
            ctx.count("source_errors")
        if cfg.use_hf_papers:
            try:
                items += ctx.tool("hf_daily_papers")(limit=50)
            except (FetchError, FetchBlocked) as e:
                ctx.event("step", "hf papers failed", "error", error=str(e)[:200])
                ctx.count("source_errors")
        for b in cfg.blogs:
            try:
                for it in ctx.tool("rss")(url=b.url, source=b.name):
                    it.update(kind="blog", external_id=None, signals={}, source_weight=b.weight)
                    items.append(it)
            except (FetchError, FetchBlocked):
                ctx.count("source_errors")
        if not items:
            raise FetchError("no reading sources returned anything")
        merged: dict[str, dict[str, Any]] = {}
        for it in items:
            key = it.get("external_id") or url_hash(it["url"])
            if key in merged:  # same paper from arXiv and HF: keep arXiv metadata, add HF signals
                merged[key]["signals"] = {
                    **(merged[key].get("signals") or {}),
                    **{k: v for k, v in (it.get("signals") or {}).items() if v},
                }
                if not merged[key].get("summary"):
                    merged[key]["summary"] = it.get("summary")
            else:
                merged[key] = it
        ctx.count("discovered", len(merged))
        return list(merged.values())

    def _store(self, ctx: AgentContext, items: list[dict[str, Any]]) -> None:
        cfg = self.config
        weights = get_weights(ctx.platform)
        horizon = utcnow() - timedelta(days=cfg.lookback_days)
        kept = filtered = 0
        with ctx.db() as s:
            hashes = [url_hash(i["url"]) for i in items]
            existing = {
                r.url_hash: r for r in s.scalars(select(ReadingItem).where(ReadingItem.url_hash.in_(hashes)))
            }
            for it in items:
                pub = it.get("published")
                if pub and pub < horizon:
                    filtered += 1
                    continue
                score, topics = score_item(it, cfg, weights, it.get("source_weight", 1.0))
                h = url_hash(it["url"])
                row = existing.get(h)
                if row:
                    if row.status == "candidate":
                        row.signals = {**(row.signals or {}), **(it.get("signals") or {})}
                        row.score, row.topics = score, topics
                    continue
                if score <= 0:
                    filtered += 1
                    continue
                kept += 1
                s.add(
                    ReadingItem(
                        url=it["url"][:1000],
                        url_hash=h,
                        external_id=it.get("external_id"),
                        title=it["title"],
                        authors=it.get("authors"),
                        source=it["source"][:120],
                        kind=it.get("kind", "blog"),
                        published_at=pub,
                        abstract=(it.get("summary") or "")[:6000],
                        topics=topics,
                        signals=it.get("signals") or {},
                        score=score,
                        reading_minutes=estimate_minutes(it),
                    )
                )
        ctx.count("new_candidates", kept)
        ctx.count("filtered", filtered)

    def _pick(self, ctx: AgentContext) -> tuple[ReadingItem | None, bool]:
        cfg = self.config
        with ctx.db() as s:
            today = s.scalar(select(ReadingItem).where(ReadingItem.recommended_on == date.today()))
            if today:  # re-run on the same day re-sends the same pick rather than burning another
                s.expunge(today)
                return today, False
            horizon = utcnow() - timedelta(days=cfg.lookback_days)
            best = s.scalar(
                select(ReadingItem)
                .where(
                    ReadingItem.status == "candidate",
                    ReadingItem.discovered_at >= horizon,
                    ReadingItem.score >= cfg.min_score,
                )
                .order_by(ReadingItem.score.desc())
                .limit(1)
            )
            if best:
                s.expunge(best)
                return best, False
            saved = s.scalar(
                select(ReadingItem)
                .where(ReadingItem.status == "saved")
                .order_by(ReadingItem.status_changed_at.asc())
                .limit(1)
            )
            if saved:
                s.expunge(saved)
                return saved, True
        return None, False

    # ------------------------------------------------------------------ rendering
    @staticmethod
    def blocks(item: ReadingItem, from_backlog: bool = False) -> list[dict[str, Any]]:
        p = item.preview or {}
        meta = [B.esc(item.source)]
        if item.published_at:
            meta.append(f"{item.published_at:%d %b %Y}")
        if item.reading_minutes:
            meta.append(f"~{item.reading_minutes} min")
        meta.append(f"difficulty: {item.difficulty or 'unrated'}")
        authors = B.esc((item.authors or "")[:160]) + (
            "…" if item.authors and len(item.authors) > 160 else ""
        )
        blocks: list[dict[str, Any]] = [
            B.header("📚 From your backlog" if from_backlog else "📚 Today's read"),
            B.section(f"*{B.link(item.url, item.title)}*\n{authors}"),
            B.context(" · ".join(meta)),
        ]
        if p:
            blocks.append(B.section(f"*Why read it:* {B.esc(p.get('why_read'))}"))
            blocks.append(
                B.fields(
                    [
                        ("Problem", B.esc(p.get("problem"))),
                        ("Method", B.esc(p.get("method"))),
                        ("Findings", B.esc(p.get("key_findings"))),
                        ("Limitations", B.esc(p.get("limitations"))),
                    ]
                )
            )
            blocks.append(B.section(f"*Implications:* {B.esc(p.get('implications'))}"))
        else:
            blocks.append(B.section(B.esc((item.abstract or "")[:600])))
            blocks.append(B.context("⚠️ Preview unavailable (no LLM); showing the abstract."))
        blocks.append(
            B.actions(
                B.button("✅ Read", "reading_done", str(item.id), "primary"),
                B.button("🔖 Save for later", "reading_save", str(item.id)),
                B.button("🙅 Not for me", "reading_dismiss", str(item.id), "danger"),
                block_id=f"reading:{item.id}",
            )
        )
        return blocks
