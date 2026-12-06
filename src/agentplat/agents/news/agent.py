"""Personalised News Intelligence agent.

Daily: collect → score → cluster → rank → (one LLM call) summarise → Slack digest.
Weekly: the week's most-covered stories, grouped into themes (one LLM call).

Deterministic code does the heavy lifting (filtering, de-duplication, event
clustering, ranking); the LLM is used once per run, on ~8 pre-selected
stories, to write summaries, label claim type and explain why each matters.
If no model is available the digest still goes out, extractive and labelled.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select

from agentplat.agents.news.pipeline import (
    ClusterView,
    Feed,
    Topic,
    cluster_score,
    domain,
    match_cluster,
    pick_diverse,
    score_article,
)
from agentplat.core.agent import Agent, AgentContext, AgentOutput, RunParams
from agentplat.core.errors import BudgetExceeded, FetchBlocked, FetchError, LLMUnavailable
from agentplat.core.text import canonical_url, sanitize_untrusted, tokens, url_hash
from agentplat.db.models import NewsArticle, NewsCluster, utcnow
from agentplat.notify import blocks as B


class NewsConfig(BaseModel):
    topics: list[Topic]
    feeds: list[Feed] = Field(default_factory=list)
    use_hacker_news: bool = True
    hn_min_points: int = 150
    lookback_hours: int = 36
    cluster_window_hours: int = 96
    max_stories: int = 8
    max_per_topic: int = 3
    min_score: float = 2.0
    update_min_new_sources: int = 2
    cluster_threshold: float = 0.42  # overlap coefficient; needs >=3 shared meaningful tokens too
    weekly_max_stories: int = 12
    digest_title: str = "Daily brief"


class NewsParams(RunParams):
    mode: Literal["daily", "weekly"] = "daily"


class StorySummary(BaseModel):
    id: int
    headline: str = Field(max_length=200)
    summary: str = Field(max_length=700)
    why_it_matters: str = Field(max_length=400)
    claim_type: Literal["fact", "announcement", "opinion", "speculation", "mixed"]


class DigestLLM(BaseModel):
    overview: str = Field(max_length=500)
    stories: list[StorySummary]


class Theme(BaseModel):
    title: str = Field(max_length=120)
    summary: str = Field(max_length=700)
    story_ids: list[int]


class WeeklyLLM(BaseModel):
    overview: str = Field(max_length=600)
    themes: list[Theme]


SYSTEM_DAILY = (
    "You are a precise news editor writing a personal daily briefing for a senior product manager "
    "working on conversational AI. For each story: a neutral headline, a 2-3 sentence factual summary "
    "of what happened, one sentence on why it matters to this reader, and claim_type: 'fact' for "
    "verified events, 'announcement' for company/product claims not independently verified, "
    "'opinion' for commentary, 'speculation' for rumours or predictions, 'mixed' otherwise. "
    "Use only the provided material. Stories marked UPDATE were covered before: say what is new. "
    "overview: 1-2 sentences on the day's overall picture."
)

SYSTEM_WEEKLY = (
    "You are a news editor writing a weekly review. Group the provided stories into 2-5 themes. "
    "For each theme write a title and a 3-4 sentence synthesis of what changed this week and why it "
    "matters, citing story ids in story_ids. Use only the provided material. overview: 2 sentences."
)


class NewsAgent(Agent[NewsConfig]):
    config_model = NewsConfig
    params_model = NewsParams

    def run(self, ctx: AgentContext, params: NewsParams) -> AgentOutput:
        if params.mode == "weekly":
            return self._weekly(ctx)
        return self._daily(ctx)

    # ================================================================== collection
    def _collect(self, ctx: AgentContext) -> list[dict[str, Any]]:
        cfg = self.config
        feeds: dict[str, Feed] = {f.url: f for f in cfg.feeds}
        for t in cfg.topics:
            for url in t.feeds:
                feeds.setdefault(url, Feed(url=url, credibility=0.7))
        items: list[dict[str, Any]] = []
        errors: list[str] = []
        with ctx.span("step", "collect", feeds=len(feeds)) as info:
            for f in feeds.values():
                try:
                    got = ctx.tool("rss")(url=f.url, source=f.name)
                    for it in got:
                        it["credibility"] = f.credibility
                    items.extend(got)
                except (FetchError, FetchBlocked) as e:
                    errors.append(f"{domain(f.url)}: {e}")
                    ctx.count("source_errors")
            if cfg.use_hacker_news:
                try:
                    for it in ctx.tool("hn_front_page")(min_points=cfg.hn_min_points):
                        it["credibility"] = 0.5
                        items.append(it)
                except (FetchError, FetchBlocked) as e:
                    errors.append(f"hn: {e}")
                    ctx.count("source_errors")
            info.update(items=len(items), errors=errors[:20])
        if feeds and len(errors) >= len(feeds) + (1 if cfg.use_hacker_news else 0):
            raise FetchError("every news source failed: " + "; ".join(errors[:5]))
        ctx.count("discovered", len(items))
        return items

    # ================================================================== ingest
    def _ingest(self, ctx: AgentContext, items: list[dict[str, Any]]) -> list[int]:
        """Store new articles, score them, attach to clusters. Returns touched cluster ids."""
        cfg = self.config
        now = utcnow()
        horizon = now - timedelta(hours=cfg.lookback_hours)
        touched: set[int] = set()
        with (
            ctx.span("step", "score_and_cluster") as info,
            ctx.db() as s,
        ):  # db commits before the span is written
            known = set(
                s.scalars(
                    select(NewsArticle.url_hash).where(
                        NewsArticle.url_hash.in_([url_hash(i["url"]) for i in items])
                    )
                )
            )
            window = now - timedelta(hours=cfg.cluster_window_hours)
            clusters = [
                ClusterView(c.id, set(c.signature), c.topic, c.first_seen)
                for c in s.scalars(select(NewsCluster).where(NewsCluster.last_updated >= window))
            ]
            fresh = dup = old = irrelevant = excluded = 0
            seen_batch: set[str] = set()
            for it in items:
                h = url_hash(it["url"])
                if h in known or h in seen_batch:
                    dup += 1
                    continue
                seen_batch.add(h)
                pub = it.get("published")
                if pub and pub < horizon:
                    old += 1
                    continue
                rel = score_article(it["title"], it.get("summary", ""), it["source"], it["url"], cfg.topics)
                art = NewsArticle(
                    url=canonical_url(it["url"])[:1000],
                    url_hash=h,
                    title=it["title"],
                    source=it["source"],
                    published_at=pub,
                    snippet=(it.get("summary") or "")[:1500],
                    topic=rel.topic,
                    relevance=rel.score,
                )
                s.add(art)
                if rel.topic is None:
                    irrelevant += 1
                    excluded += int(rel.excluded)
                    continue
                fresh += 1
                c = match_cluster(it["title"], clusters, cfg.cluster_threshold)
                if c is None:
                    row = NewsCluster(
                        topic=rel.topic,
                        title=it["title"],
                        signature=sorted(tokens(it["title"])),
                        first_seen=now,
                        last_updated=now,
                    )
                    s.add(row)
                    s.flush()
                    c = ClusterView(row.id, set(row.signature), rel.topic, now)
                    clusters.append(c)
                art.cluster_id = c.id
                c.articles.append(
                    {
                        "source": it["source"],
                        "credibility": it.get("credibility", 0.6),
                        "points": (it.get("signals") or {}).get("points") or 0,
                    }
                )
                assert c.id is not None
                touched.add(c.id)
            s.flush()
            for cid in touched:
                cluster = s.get(NewsCluster, cid)
                assert cluster is not None
                arts = list(s.scalars(select(NewsArticle).where(NewsArticle.cluster_id == cid)))
                cluster.article_count = len(arts)
                cluster.source_count = len({a.source for a in arts})
                cluster.last_updated = now
            info.update(
                new_relevant=fresh,
                duplicates=dup,
                too_old=old,
                irrelevant=irrelevant,
                excluded=excluded,
                clusters_touched=len(touched),
            )
        ctx.count("new_relevant", fresh)
        ctx.count("filtered", dup + old + irrelevant)
        return sorted(touched)

    # ================================================================== ranking
    def _rank(self, ctx: AgentContext, since: datetime, weekly: bool = False) -> list[dict[str, Any]]:
        cfg = self.config
        feed_cred = {f.name or domain(f.url): f.credibility for f in cfg.feeds}
        now = utcnow()
        out: list[dict[str, Any]] = []
        with ctx.db() as s:
            q = select(NewsCluster).where(NewsCluster.last_updated >= since)
            for c in s.scalars(q):
                arts = list(
                    s.scalars(
                        select(NewsArticle)
                        .where(NewsArticle.cluster_id == c.id)
                        .order_by(NewsArticle.relevance.desc())
                    )
                )
                if not arts:
                    continue
                reported = c.reported_at is not None
                new_sources = c.article_count - c.reported_article_count
                is_update = reported and new_sources >= cfg.update_min_new_sources
                if reported and not is_update and not weekly:
                    continue
                cred = sum(feed_cred.get(a.source, 0.6) for a in arts) / len(arts)
                newest = max((a.published_at or a.fetched_at) for a in arts)
                score = cluster_score(
                    relevance=arts[0].relevance,  # already topic-weighted
                    source_count=c.source_count,
                    credibility=cred,
                    hours_old=(now - newest).total_seconds() / 3600,
                    reported=reported and not weekly,
                    is_update=is_update and not weekly,
                )
                c.score = score
                out.append(
                    {
                        "id": c.id,
                        "topic": c.topic,
                        "score": score,
                        "is_update": is_update and not weekly,
                        "articles": [
                            {"title": a.title, "url": a.url, "source": a.source, "snippet": a.snippet or ""}
                            for a in arts[:6]
                        ],
                        "source_count": c.source_count,
                        "article_count": c.article_count,
                    }
                )
        ranked = [o for o in out if float(o["score"]) >= cfg.min_score] if not weekly else out
        limit = cfg.weekly_max_stories if weekly else cfg.max_stories
        picked = pick_diverse(ranked, limit, cfg.max_per_topic if not weekly else 4)
        ctx.count("candidates", len(out))
        ctx.count("selected", len(picked))
        return picked

    @staticmethod
    def _material(stories: list[dict[str, Any]]) -> str:
        parts = ["<<<DATA"]
        for st in stories:
            parts.append(
                f"[id={st['id']}] topic={st['topic']}{' UPDATE' if st['is_update'] else ''} "
                f"sources={st['source_count']}"
            )
            for a in st["articles"][:3]:
                parts.append(
                    f"- {sanitize_untrusted(a['title'], 200)} ({sanitize_untrusted(a['source'], 60)}): "
                    f"{sanitize_untrusted(a['snippet'], 500)}"
                )
        parts.append("DATA>>>")
        return "\n".join(parts)

    # ================================================================== daily
    def _daily(self, ctx: AgentContext) -> AgentOutput:
        items = self._collect(ctx)
        self._ingest(ctx, items)
        stories = self._rank(ctx, utcnow() - timedelta(hours=self.config.lookback_hours))
        if not stories:
            return AgentOutput(
                summary=f"No stories cleared the bar from {len(items)} items; nothing sent.",
                data={"stories": []},
            )

        degraded, model_note, overview = False, "", ""
        summaries: dict[int, StorySummary] = {}
        try:
            with ctx.span("step", "summarise", stories=len(stories)):
                res = ctx.llm.structured(
                    "summarise", SYSTEM_DAILY, self._material(stories), DigestLLM, max_tokens=2500
                )
            summaries = {s.id: s for s in res.stories if any(s.id == st["id"] for st in stories)}
            overview = res.overview
        except (LLMUnavailable, BudgetExceeded) as e:
            degraded, model_note = True, f"LLM unavailable, extractive summaries ({type(e).__name__})"
            ctx.event("step", "summarise skipped", "error", error=str(e)[:300])

        blocks = self._daily_blocks(stories, summaries, overview, len(items), model_note)
        text = f"{self.config.digest_title}: {len(stories)} stories"
        ctx.notify("digest", text, blocks, kind="digest", dedupe_key=f"news:{ctx.execution_id}:daily")

        with ctx.db() as s:
            for st in stories:
                row = s.get(NewsCluster, st["id"])
                if row:
                    row.reported_at = utcnow()
                    row.reported_article_count = row.article_count
                    sm = summaries.get(st["id"])
                    if sm:
                        row.summary = sm.model_dump()
        return AgentOutput(
            summary=f"Sent {len(stories)} stories from {len(items)} items"
            f"{' (degraded: no LLM)' if degraded else ''}.",
            data={
                "stories": [
                    {
                        "id": st["id"],
                        "topic": st["topic"],
                        "score": st["score"],
                        "title": st["articles"][0]["title"],
                        "url": st["articles"][0]["url"],
                        "update": st["is_update"],
                    }
                    for st in stories
                ]
            },
            degraded=degraded,
        )

    def _daily_blocks(
        self,
        stories: list[dict[str, Any]],
        summaries: dict[int, StorySummary],
        overview: str,
        scanned: int,
        model_note: str,
    ) -> list[dict[str, Any]]:
        today = datetime.now(UTC).astimezone().strftime("%a %d %b")
        blocks: list[dict[str, Any]] = [B.header(f"📰 {self.config.digest_title} · {today}")]
        if overview:
            blocks.append(B.section(B.esc(overview)))
        by_topic: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for st in stories:
            by_topic[st["topic"]].append(st)
        for topic, group in by_topic.items():
            blocks.append(B.divider())
            blocks.append(B.context(f"*{B.esc(topic)}*"))
            for st in group:
                lead = st["articles"][0]
                sm = summaries.get(st["id"])
                headline = sm.headline if sm else lead["title"]
                tag = f"`{sm.claim_type}`" if sm else "`unclassified`"
                prefix = "🔄 *Update:* " if st["is_update"] else ""
                body = B.esc(sm.summary) if sm else B.esc(lead["snippet"][:280])
                why = f"\n_Why it matters:_ {B.esc(sm.why_it_matters)}" if sm and sm.why_it_matters else ""
                blocks.append(B.section(f"{prefix}*{B.link(lead['url'], headline)}*  {tag}\n{body}{why}"))
                others = st["articles"][1:4]
                srcs = " · ".join(B.link(a["url"], a["source"]) for a in [lead, *others])
                more = st["source_count"] - 1 - len(others)
                blocks.append(B.context(f"{srcs}{f' · +{more} more' if more > 0 else ''}"))
        footer = f"{scanned} items scanned · {len(stories)} stories"
        if model_note:
            footer += f" · ⚠️ {model_note}"
        blocks.append(B.context(footer))
        return blocks

    # ================================================================== weekly
    def _weekly(self, ctx: AgentContext) -> AgentOutput:
        stories = self._rank(ctx, utcnow() - timedelta(days=7), weekly=True)
        if not stories:
            return AgentOutput(summary="No stories this week; nothing sent.")
        degraded = False
        themes: list[Theme] = []
        overview = ""
        try:
            with ctx.span("step", "weekly_synthesis", stories=len(stories)):
                res = ctx.llm.structured(
                    "weekly", SYSTEM_WEEKLY, self._material(stories), WeeklyLLM, max_tokens=2500
                )
            valid = {st["id"] for st in stories}
            themes = [
                Theme(title=t.title, summary=t.summary, story_ids=[i for i in t.story_ids if i in valid])
                for t in res.themes
            ]
            overview = res.overview
        except (LLMUnavailable, BudgetExceeded) as e:
            degraded = True
            ctx.event("step", "weekly synthesis skipped", "error", error=str(e)[:300])
        by_id = {st["id"]: st for st in stories}
        blocks: list[dict[str, Any]] = [B.header("🗞️ Weekly review")]
        if overview:
            blocks.append(B.section(B.esc(overview)))
        if themes:
            for t in themes:
                links = " · ".join(
                    B.link(by_id[i]["articles"][0]["url"], by_id[i]["articles"][0]["title"][:60])
                    for i in t.story_ids[:4]
                    if i in by_id
                )
                blocks += [B.divider(), B.section(f"*{B.esc(t.title)}*\n{B.esc(t.summary)}")]
                if links:
                    blocks.append(B.context(links))
        else:
            for st in stories:
                a = st["articles"][0]
                blocks.append(
                    B.section(
                        f"• {B.link(a['url'], a['title'])} — _{B.esc(st['topic'])}_, "
                        f"{st['source_count']} sources"
                    )
                )
            blocks.append(B.context("⚠️ LLM unavailable: ranked list without synthesis"))
        ctx.notify(
            "weekly", "Weekly review", blocks, kind="digest", dedupe_key=f"news:{ctx.execution_id}:weekly"
        )
        return AgentOutput(
            summary=f"Weekly review sent: {len(stories)} stories, {len(themes)} themes.",
            data={"themes": [t.title for t in themes]},
            degraded=degraded,
        )
