"""Pure, testable pieces of the news pipeline: relevance, clustering, ranking."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from agentplat.core.text import keyword_hits, overlap, tokens


class Topic(BaseModel):
    name: str
    keywords: list[str]
    exclude: list[str] = Field(default_factory=list)
    weight: float = 1.0
    feeds: list[str] = Field(default_factory=list)
    preferred_sources: list[str] = Field(default_factory=list)  # domains or source names


class Feed(BaseModel):
    url: str
    name: str | None = None
    credibility: float = Field(0.7, ge=0, le=1)


def domain(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


@dataclass
class Relevance:
    topic: str | None
    score: float
    excluded: bool = False


def score_article(title: str, summary: str, source: str, url: str, topics: list[Topic]) -> Relevance:
    """Best-matching topic for an article. Title hits count double; exclusions veto a topic."""
    best = Relevance(None, 0.0)
    any_excluded = False
    for t in topics:
        text = f"{title} {summary}"
        if t.exclude and keyword_hits(text, t.exclude):
            any_excluded = True
            continue
        hits = 2 * keyword_hits(title, t.keywords) + keyword_hits(summary, t.keywords)
        if not hits:
            continue
        s = min(hits, 6) * t.weight
        d = domain(url)
        if any(p.lower() in (d, source.lower()) or d.endswith("." + p.lower()) for p in t.preferred_sources):
            s += 0.5 * t.weight
        if s > best.score:
            best = Relevance(t.name, s)
    if best.topic is None and any_excluded:
        best.excluded = True
    return best


@dataclass
class ClusterView:
    id: int | None
    signature: set[str]
    topic: str
    first_seen: datetime
    articles: list[dict[str, Any]] = field(default_factory=list)


def match_cluster(title: str, clusters: list[ClusterView], threshold: float = 0.42) -> ClusterView | None:
    """Same story if headline tokens overlap strongly. Needs ≥3 meaningful tokens to avoid false merges."""
    sig = tokens(title)
    if len(sig) < 3:
        return None
    best, best_score = None, 0.0
    for c in clusters:
        if len(c.signature) < 3:
            continue
        shared = len(sig & c.signature)
        if shared < 3:
            continue
        s = overlap(sig, c.signature)
        if s > best_score:
            best, best_score = c, s
    return best if best_score >= threshold else None


def cluster_score(
    *,
    relevance: float,
    source_count: int,
    credibility: float,
    hours_old: float,
    hn_points: int = 0,
    reported: bool = False,
    is_update: bool = False,
) -> float:
    """Relevance + importance (independent coverage) + credibility + novelty, decayed by age."""
    importance = 1.5 * math.log2(1 + source_count)
    social = 0.5 * math.log10(1 + hn_points)
    novelty = 0.3 if is_update else (0.0 if reported else 1.0)
    decay = 0.5 ** (max(hours_old, 0) / 36)  # half-life 36h
    return round((relevance + importance + credibility + social + novelty) * (0.5 + 0.5 * decay), 3)


def pick_diverse(items: list[dict[str, Any]], limit: int, per_topic: int = 3) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for it in sorted(items, key=lambda x: x["score"], reverse=True):
        t = it["topic"]
        if counts.get(t, 0) >= per_topic:
            continue
        out.append(it)
        counts[t] = counts.get(t, 0) + 1
        if len(out) >= limit:
            break
    return out
