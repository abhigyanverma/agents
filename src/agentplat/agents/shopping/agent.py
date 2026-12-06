"""Personalised Shopping & Deal Discovery agent.

Two modes, scheduled separately:

* ``watch`` - check every watched product URL (published structured data
  only), store a price point, alert immediately on: target price reached,
  back in stock, or a *genuine* drop - measured against our own price
  history, never the retailer's "was" price.
* ``digest`` - scan deal/editorial feeds for your categories, brands and
  budgets, match free-text watches, and send one consolidated digest.

It never buys, never logs in, never bypasses robots.txt or bot challenges.
"""

from __future__ import annotations

import re
import statistics
from collections import defaultdict
from datetime import timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select

from agentplat.core.agent import Agent, AgentContext, AgentOutput, RunParams
from agentplat.core.errors import FetchBlocked, FetchError
from agentplat.core.text import keyword_hits, url_hash
from agentplat.db.models import Deal, PricePoint, Product, utcnow
from agentplat.notify import blocks as B
from agentplat.tools.shopping import domain_of, parse_inr

_PCT_OFF = re.compile(r"(\d{1,2})\s*%\s*off", re.I)
DEAL_WORDS = [
    "deal",
    "deals",
    "price drop",
    "sale",
    "discount",
    "offer",
    "lowest price",
    "price cut",
    "% off",
    "bargain",
    "coupon",
]


class Category(BaseModel):
    name: str
    keywords: list[str]
    brands: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    max_budget: float | None = None
    weight: float = 1.0


class DealFeed(BaseModel):
    url: str
    name: str | None = None
    deal_only: bool = False  # feed is entirely deals (no need for deal words)


class ShoppingConfig(BaseModel):
    categories: list[Category]
    deal_feeds: list[DealFeed] = Field(default_factory=list)
    reddit_subreddits: list[str] = Field(default_factory=list)
    allowed_domains: list[str] = Field(default_factory=list)
    price_drop_alert_pct: float = 10.0
    history_window_days: int = 30
    min_history_points: int = 3
    max_digest_items: int = 12
    max_notable_items: int = 5  # non-deal announcements in your categories
    min_deal_score: float = 2.0


class ShoppingParams(RunParams):
    mode: Literal["watch", "digest"] = "watch"


class ShoppingAgent(Agent[ShoppingConfig]):
    config_model = ShoppingConfig
    params_model = ShoppingParams

    def run(self, ctx: AgentContext, params: ShoppingParams) -> AgentOutput:
        return self._watch(ctx) if params.mode == "watch" else self._digest(ctx)

    # ================================================================== watch
    def _watch(self, ctx: AgentContext) -> AgentOutput:
        with ctx.db() as s:
            products = list(
                s.scalars(select(Product).where(Product.active.is_(True), Product.url.isnot(None)))
            )
        alerts = checked = blocked = 0
        for p in products:
            ctx.check_deadline()
            assert p.url is not None
            try:
                info = ctx.tool("product_page")(url=p.url, allowed_domains=self.config.allowed_domains)
            except FetchBlocked as e:
                blocked += 1
                self._mark(ctx, p.id, status=e.reason, error=str(e))
                continue
            except FetchError as e:
                self._mark(ctx, p.id, status="error", error=str(e))
                ctx.count("source_errors")
                continue
            checked += 1
            if info["price"] is None:
                self._mark(
                    ctx, p.id, status="unparsed", error="no structured price on page", title=info.get("title")
                )
                continue
            alerts += self._record_and_evaluate(ctx, p.id, info)
        ctx.count("discovered", checked)
        ctx.count("filtered", blocked)
        return AgentOutput(
            summary=f"Checked {checked}/{len(products)} watched products, {alerts} alerts, "
            f"{blocked} blocked by robots/bot rules.",
            data={"checked": checked, "alerts": alerts, "blocked": blocked},
        )

    @staticmethod
    def _mark(
        ctx: AgentContext, pid: int, *, status: str, error: str | None = None, title: str | None = None
    ) -> None:
        with ctx.db() as s:
            p = s.get(Product, pid)
            if p:
                p.last_checked, p.last_status, p.last_error = utcnow(), status, (error or "")[:500] or None
                if title and not p.title:
                    p.title = title[:500]

    def _record_and_evaluate(self, ctx: AgentContext, pid: int, info: dict[str, Any]) -> int:
        cfg = self.config
        price, avail = float(info["price"]), info.get("availability")
        now = utcnow()
        with ctx.db() as s:
            p = s.get(Product, pid)
            assert p is not None
            prev_avail = p.last_availability
            history = [
                pp.price
                for pp in s.scalars(
                    select(PricePoint).where(
                        PricePoint.product_id == pid,
                        PricePoint.ts >= now - timedelta(days=cfg.history_window_days),
                        PricePoint.price.isnot(None),
                    )
                )
                if pp.price is not None
            ]
            all_time_low = min(history) if history else None
            s.add(
                PricePoint(
                    product_id=pid,
                    ts=now,
                    price=price,
                    currency=info.get("currency") or p.currency,
                    availability=avail,
                    source=info.get("source") or "page",
                )
            )
            p.last_checked, p.last_status, p.last_error = now, "ok", None
            p.last_price, p.last_availability = price, avail
            p.title = p.title or (info.get("title") or "")[:500] or None
            p.retailer = info.get("retailer") or p.retailer
            if info.get("brand") or info.get("sku"):
                p.specs = {**(p.specs or {}), "brand": info.get("brand"), "sku": info.get("sku")}
            title, url, target, currency = p.title or url_short(p.url), p.url, p.target_price, p.currency
            want_stock = p.notify_in_stock

        reasons: list[str] = []
        keys: list[str] = []
        if target is not None and price <= target:
            reasons.append(f"🎯 at or below your target of {B.money(target, currency)}")
            keys.append(f"shop:target:{pid}:{int(price)}")
        if want_stock and avail == "in_stock" and prev_avail in ("out_of_stock", "preorder"):
            reasons.append("📦 back in stock")
            keys.append(f"shop:stock:{pid}:{now:%Y-%m-%d}")
        if len(history) >= cfg.min_history_points:
            median = statistics.median(history)
            drop = (median - price) / median * 100 if median else 0
            if drop >= cfg.price_drop_alert_pct:
                low = " — lowest we've seen" if all_time_low is None or price <= all_time_low else ""
                reasons.append(
                    f"📉 {drop:.0f}% below its {cfg.history_window_days}-day median "
                    f"({B.money(median, currency)}){low}"
                )
                keys.append(f"shop:drop:{pid}:{int(price)}")
        if not reasons:
            return 0
        blocks = [
            B.section(f"*{B.link(url or '', title)}*\n" + "\n".join(reasons)),
            B.fields(
                [
                    ("Price", B.money(price, currency)),
                    ("Availability", avail or "unknown"),
                    ("Retailer", info.get("retailer") or "?"),
                    ("History", f"{len(history)} checks in {cfg.history_window_days}d"),
                ]
            ),
            B.context(
                "Price read from the retailer's published product data. Nothing is purchased automatically."
            ),
        ]
        ctx.notify(
            "alert",
            f"Price alert: {title} {B.money(price, currency)}",
            blocks,
            kind="alert",
            dedupe_key="|".join(keys)[:200],
        )
        return 1

    # ================================================================== digest
    def _digest(self, ctx: AgentContext) -> AgentOutput:
        cfg = self.config
        items: list[dict[str, Any]] = []
        errors = 0
        for f in cfg.deal_feeds:
            try:
                for it in ctx.tool("rss")(url=f.url, source=f.name):
                    it["deal_only"] = f.deal_only
                    items.append(it)
            except (FetchError, FetchBlocked):
                errors += 1
                ctx.count("source_errors")
        for sub in cfg.reddit_subreddits:
            try:
                for it in ctx.tool("reddit_listing")(subreddit=sub):
                    it["deal_only"] = True
                    items.append(it)
            except (FetchError, FetchBlocked):
                errors += 1
        ctx.count("discovered", len(items))

        with ctx.db() as s:
            watches = [
                (w.id, w.query, w.target_price)
                for w in s.scalars(select(Product).where(Product.active.is_(True), Product.query.isnot(None)))
            ]
            known = set(
                s.scalars(
                    select(Deal.guid_hash).where(
                        Deal.guid_hash.in_([url_hash(i.get("guid") or i["url"]) for i in items])
                    )
                )
            )

        fresh: list[dict[str, Any]] = []
        filtered = 0
        with ctx.db() as s:
            for it in items:
                h = url_hash(it.get("guid") or it["url"])
                if h in known:
                    filtered += 1
                    continue
                known.add(h)
                text = f"{it['title']} {it.get('summary', '')}"
                price = parse_inr(it["title"]) or parse_inr(it.get("summary", ""))
                watch_hit = next((w for w in watches if w[1] and keyword_hits(text, [w[1]])), None)
                cat, score, is_deal = self._categorise(text, price, it.get("deal_only", False))
                if watch_hit:
                    score += 5
                deal = Deal(
                    guid_hash=h,
                    title=it["title"][:500],
                    url=it["url"][:1000],
                    source=it["source"][:200],
                    category=cat,
                    price=price,
                    score=score,
                    matched_watch_id=watch_hit[0] if watch_hit else None,
                )
                s.add(deal)
                if score < cfg.min_deal_score and not watch_hit:
                    filtered += 1
                    continue
                pct = _PCT_OFF.search(text)
                fresh.append(
                    {
                        "title": it["title"],
                        "url": it["url"],
                        "source": it["source"],
                        "category": cat,
                        "price": price,
                        "score": score,
                        "claimed_off": int(pct.group(1)) if pct else None,
                        "watch": watch_hit,
                        "is_deal": is_deal or bool(watch_hit),
                    }
                )
        ctx.count("filtered", filtered)

        alerts = 0
        for d in fresh:
            w = d["watch"]
            if not w:
                continue
            if w[2] is not None and d["price"] is not None and d["price"] > w[2]:
                continue
            alerts += 1
            ctx.notify(
                "alert",
                f"Watch match: {d['title']}",
                [
                    B.section(f"🔔 *Matches your watch “{B.esc(w[1])}”*\n{B.link(d['url'], d['title'])}"),
                    B.context(
                        f"{B.esc(d['source'])}{' · ' + B.money(d['price']) if d['price'] else ''}"
                        " · claimed prices are the seller's, unverified"
                    ),
                ],
                kind="alert",
                dedupe_key=f"shop:watchmatch:{w[0]}:{url_hash(d['url'])[:16]}",
            )

        ranked = sorted(fresh, key=lambda d: d["score"], reverse=True)
        top = [d for d in ranked if d["is_deal"]][: cfg.max_digest_items]
        top += [d for d in ranked if not d["is_deal"]][: cfg.max_notable_items]
        if top:
            ctx.notify(
                "digest",
                f"Deals digest: {len(top)} finds",
                self._digest_blocks(top, len(items)),
                kind="digest",
                dedupe_key=f"shop:{ctx.execution_id}:digest",
            )
        with ctx.db() as s:
            for d in top:
                row = s.scalar(select(Deal).where(Deal.guid_hash == url_hash(d["url"])))
                if row:
                    row.notified_at = utcnow()
        return AgentOutput(
            summary=f"{len(items)} feed items, {len(fresh)} relevant, {len(top)} in digest, "
            f"{alerts} watch alerts, {errors} feeds failed.",
            data={"digest": len(top), "alerts": alerts},
        )

    def _categorise(self, text: str, price: float | None, deal_only: bool) -> tuple[str | None, float, bool]:
        best: tuple[str | None, float] = (None, 0.0)
        is_deal = deal_only or keyword_hits(text, DEAL_WORDS) > 0
        for c in self.config.categories:
            if c.exclude and keyword_hits(text, c.exclude):
                continue
            hits = keyword_hits(text, c.keywords) + 1.5 * keyword_hits(text, c.brands)
            if not hits:
                continue
            if c.max_budget is not None and price is not None and price > c.max_budget:
                continue
            score = min(hits, 5) * c.weight + (2.0 if is_deal else 0.0)
            if score > best[1]:
                best = (c.name, score)
        return best[0], best[1], is_deal and best[0] is not None

    def _digest_blocks(self, deals: list[dict[str, Any]], scanned: int) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = [B.header("🛍️ Deals & discoveries")]

        def line(d: dict[str, Any]) -> str:
            bits = [B.link(d["url"], d["title"])]
            if d["price"]:
                bits.append(B.money(d["price"]))
            if d["claimed_off"]:
                bits.append(f"claims {d['claimed_off']}% off (unverified)")
            if d["watch"]:
                bits.append("🔔 watch match")
            return "• " + " · ".join(bits) + f"  _{B.esc(d['source'])}_"

        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for d in deals:
            if d["is_deal"]:
                groups[d["category"] or "Other"].append(d)
        for cat, ds in groups.items():
            blocks += [B.divider(), B.section(f"*{B.esc(cat)}*\n" + "\n".join(line(d) for d in ds))]
        notable = [d for d in deals if not d["is_deal"]]
        if notable:
            blocks += [
                B.divider(),
                B.section(
                    "*New & notable in your categories*\n"
                    + "\n".join(line(d) + f" · {B.esc(d['category'] or '')}" for d in notable)
                ),
            ]
        blocks.append(
            B.context(
                f"{scanned} feed items scanned. Discounts are only called genuine when our own "
                "price history supports it; use /watch <url> to start tracking one."
            )
        )
        return blocks


def url_short(url: str | None) -> str:
    return domain_of(url) if url else "product"
