"""Slash-command and button handlers, independent of Slack transport (unit-testable).

Every handler checks the caller against ``slack.allowed_user_ids``. Inbound
payloads are de-duplicated via the ``slack_events`` ledger because Slack may
redeliver an envelope that was not acknowledged in time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any

from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError

from agentplat.core.errors import FetchBlocked, FetchError
from agentplat.core.text import url_hash
from agentplat.db.models import Execution, Product, ReadingItem, SlackEvent
from agentplat.notify import blocks as B

if TYPE_CHECKING:
    from agentplat.core.platform import Platform

STATUS_EMOJI = {
    "healthy": "🟢",
    "new": "⚪",
    "degraded": "🟡",
    "stale": "🟠",
    "failing": "🔴",
    "paused": "⏸️",
    "disabled": "⛔",
}
_URL = re.compile(r"https?://\S+")
_PRICE = re.compile(
    r"(?:under|below|<=?|max|budget)\s*(?:₹|rs\.?|inr)?\s*([0-9][0-9,]*(?:\.\d+)?)\s*(k)?", re.I
)


@dataclass
class Reply:
    text: str
    blocks: list[dict[str, Any]] = field(default_factory=list)
    public: bool = False


def first_delivery(platform: Platform, key: str, user_id: str | None, kind: str) -> bool:
    """True the first time we see ``key``; False for redeliveries."""
    try:
        with platform.db.session() as s:
            s.add(SlackEvent(key=key[:200], user_id=user_id, kind=kind))
        return True
    except IntegrityError:
        return False


def authorized(platform: Platform, user_id: str) -> Reply | None:
    allowed = platform.config.slack.allowed_user_ids
    if user_id in allowed:
        return None
    hint = "" if allowed else " (SLACK_ALLOWED_USER_IDS is empty: add your member ID to .env)"
    return Reply(f"⛔ You're not authorised to control these agents. Your Slack ID is `{user_id}`{hint}.")


# ============================================================================ /agents


def agents_command(platform: Platform, user_id: str, text: str) -> Reply:
    if (denied := authorized(platform, user_id)) is not None:
        return denied
    parts = text.strip().split()
    sub = parts[0].lower() if parts else ""
    arg = parts[1] if len(parts) > 1 else ""
    if sub in ("", "list", "status"):
        return _agents_status(platform, detailed=sub == "status")
    if sub in ("pause", "resume", "run", "history"):
        if not arg:
            return Reply(f"Usage: `/agents {sub} <agent>` — agents: {', '.join(platform.registry.ids())}")
        agent_id = platform.registry.resolve_id(arg)
        if not agent_id:
            return Reply(f"Unknown agent `{B.esc(arg)}`. Try: {', '.join(platform.registry.ids())}")
        if sub == "pause":
            platform.set_paused(agent_id, True, note=f"paused from Slack by <@{user_id}>")
            return Reply(
                f"⏸️ Paused *{agent_id}*. Scheduled runs will be skipped until `/agents resume {agent_id}`."
            )
        if sub == "resume":
            platform.set_paused(agent_id, False)
            return Reply(f"▶️ Resumed *{agent_id}*.")
        if sub == "run":
            params: dict[str, Any] = {}
            if len(parts) > 2 and "=" not in parts[2]:
                params["mode"] = parts[2]
            exec_id, _, msg = platform.runtime.submit(agent_id, trigger="slack", params=params)
            if not exec_id:
                return Reply(f"Can't run *{agent_id}*: {msg}.")
            return Reply(f"🚀 *{agent_id}* queued (execution `{exec_id[:8]}`). Results post to its channel.")
        return _history(platform, agent_id)
    return Reply("Usage: `/agents [status|pause|resume|run|history] [agent]`")


def _agents_status(platform: Platform, detailed: bool) -> Reply:
    rows = []
    sched = platform.scheduler
    for h in platform.health.all():
        spec = platform.registry.snapshot.specs.get(h.agent_id)
        nxt = sched.next_run(h.agent_id) if sched else None
        line = f"{STATUS_EMOJI.get(h.status, '❔')} *{h.agent_id}* — {h.status}"
        if detailed:
            last_ok = f"{h.last_success:%d %b %H:%M}" if h.last_success else "never"
            line += f"\n      last success {last_ok} · next {f'{nxt:%d %b %H:%M}' if nxt else '—'} · {B.esc(h.reason)}"
        elif spec:
            line += f" · _{B.esc(spec.name)}_"
        rows.append(line)
    st = platform.health.platform_status()
    footer = (
        f"DB {'ok' if st['database'] else 'DOWN'} · scheduler {'on' if st['scheduler'] else 'off'} · "
        f"LLM {'available' if st['llm_available'] else 'unavailable'} · queue {st['queue_depth']}"
    )
    errors = st["registry_errors"]
    blocks = [B.header("🤖 Agents"), B.section("\n".join(rows) or "No agents registered."), B.context(footer)]
    if errors:
        blocks.append(
            B.section(
                "*Invalid manifests:*\n" + "\n".join(f"• `{k}`: {B.esc(v[:150])}" for k, v in errors.items())
            )
        )
    return Reply("Agents status", blocks)


def _history(platform: Platform, agent_id: str, limit: int = 8) -> Reply:
    with platform.db.session() as s:
        rows = list(
            s.scalars(
                select(Execution)
                .where(Execution.agent_id == agent_id)
                .order_by(desc(Execution.queued_at))
                .limit(limit)
            )
        )
    if not rows:
        return Reply(f"No executions yet for *{agent_id}*.")
    icon = {"success": "✅", "failed": "❌", "running": "⏳", "queued": "🕒", "skipped": "⏭️"}
    lines = []
    for e in rows:
        dur = f"{e.duration_ms / 1000:.0f}s" if e.duration_ms else "—"
        detail = B.esc((e.error if e.status == "failed" else e.summary) or "")[:120]
        lines.append(
            f"{icon.get(e.status, '•')} {e.queued_at:%d %b %H:%M} · {e.trigger} · {dur} · `{e.id[:8]}` {detail}"
        )
    return Reply(f"History for {agent_id}", [B.header(f"History · {agent_id}"), B.section("\n".join(lines))])


# ============================================================================ /reading


def reading_command(platform: Platform, user_id: str, text: str) -> Reply:
    if (denied := authorized(platform, user_id)) is not None:
        return denied
    from agentplat.agents.reading.agent import ReadingAgent, apply_feedback

    sub = text.strip().lower()
    with platform.db.session() as s:
        item = s.scalar(
            select(ReadingItem)
            .where(ReadingItem.recommended_on.isnot(None))
            .order_by(desc(ReadingItem.recommended_on))
            .limit(1)
        )
        if item:
            s.expunge(item)
    if sub in ("backlog", "saved"):
        with platform.db.session() as s:
            saved = list(
                s.scalars(
                    select(ReadingItem)
                    .where(ReadingItem.status == "saved")
                    .order_by(ReadingItem.status_changed_at.desc())
                    .limit(10)
                )
            )
        if not saved:
            return Reply("Your reading backlog is empty.")
        return Reply(
            "Backlog",
            [
                B.header("🔖 Reading backlog"),
                B.section("\n".join(f"• {B.link(i.url, i.title)} _({B.esc(i.source)})_" for i in saved)),
            ],
        )
    if not item:
        return Reply("No recommendation yet. Try `/agents run reading`.")
    if sub in ("done", "read", "save", "dismiss"):
        action = {"read": "done"}.get(sub, sub)
        apply_feedback(platform, item.id, action, user_id)
        verb = {"done": "marked as read ✅", "save": "saved for later 🔖", "dismiss": "dismissed 🙅"}[action]
        return Reply(f"“{item.title[:80]}” {verb}. Future picks will take this into account.")
    stale = "" if item.recommended_on == date.today() else f" (from {item.recommended_on:%d %b})"
    return Reply(f"Today's read{stale}", ReadingAgent.blocks(item))


def reading_action(platform: Platform, user_id: str, action_id: str, value: str) -> Reply:
    if (denied := authorized(platform, user_id)) is not None:
        return denied
    from agentplat.agents.reading.agent import apply_feedback

    action = action_id.removeprefix("reading_")
    try:
        item = apply_feedback(platform, int(value), action, user_id)
    except ValueError:
        return Reply("Unknown action.")
    if not item:
        return Reply("That item no longer exists.")
    verb = {"done": "Marked as read ✅", "save": "Saved for later 🔖", "dismiss": "Dismissed 🙅"}[action]
    return Reply(f"{verb}: “{item.title[:80]}”")


# ============================================================================ shopping


def watchlist_command(platform: Platform, user_id: str, text: str) -> Reply:
    if (denied := authorized(platform, user_id)) is not None:
        return denied
    with platform.db.session() as s:
        rows = list(
            s.scalars(select(Product).where(Product.active.is_(True)).order_by(Product.category, Product.id))
        )
    if not rows:
        return Reply(
            "Your watchlist is empty. Add one with `/watch <product URL or search words> [under ₹N]`."
        )
    lines = []
    for p in rows:
        target = f" · target {B.money(p.target_price, p.currency)}" if p.target_price else ""
        if p.url:
            price = B.money(p.last_price, p.currency) if p.last_price else "not checked yet"
            status = "" if p.last_status in (None, "ok") else f" · ⚠️ {p.last_status}"
            lines.append(
                f"`#{p.id}` {B.link(p.url, p.title or p.retailer or 'product')} — {price}"
                f"{' · ' + p.last_availability if p.last_availability else ''}{target}{status}"
            )
        else:
            lines.append(f"`#{p.id}` 🔎 “{B.esc(p.query)}” (matched against deal feeds){target}")
    return Reply(
        "Watchlist",
        [
            B.header("👀 Watchlist"),
            B.section("\n".join(lines)[:2900]),
            B.context("Remove with `/watch remove <#id>`"),
        ],
    )


def watch_command(platform: Platform, user_id: str, text: str) -> Reply:
    if (denied := authorized(platform, user_id)) is not None:
        return denied
    return add_watch(platform, user_id, text)


def add_watch(platform: Platform, user_id: str, text: str) -> Reply:
    """Create/remove a watch. Callers must have authorised the user already."""
    text = text.strip()
    if not text:
        return Reply("Usage: `/watch <product URL or search words> [under ₹N]` · `/watch remove <#id>`")
    m_rm = re.fullmatch(r"(?:remove|rm|delete)\s+#?(\d+)", text, re.I)
    if m_rm:
        with platform.db.session() as s:
            p = s.get(Product, int(m_rm.group(1)))
            if not p or not p.active:
                return Reply("No such watch.")
            p.active = False
        return Reply(f"Removed watch #{m_rm.group(1)}.")
    target = None
    m_price = _PRICE.search(text)
    if m_price:
        target = float(m_price.group(1).replace(",", "")) * (1000 if m_price.group(2) else 1)
        text = (text[: m_price.start()] + text[m_price.end() :]).strip()
    m_url = _URL.search(text)
    spec = platform.registry.snapshot.specs.get("shopping")
    allowed = (spec.config.get("allowed_domains") if spec else None) or []
    with platform.db.session() as s:
        if m_url:
            url = m_url.group(0).rstrip(">")
            try:
                platform.http.check_url(url)
            except (FetchBlocked, FetchError) as e:
                return Reply(f"Can't watch that URL: {e}")
            from agentplat.tools.shopping import domain_of

            dom = domain_of(url)
            h = url_hash(url)
            existing = s.scalar(select(Product).where(Product.url_hash == h))
            if existing:
                existing.active, existing.target_price = True, target or existing.target_price
                return Reply(f"Already watching #{existing.id}; updated.")
            p = Product(url=url[:1000], url_hash=h, retailer=dom, target_price=target, added_by=user_id)
            s.add(p)
            s.flush()
            note = (
                ""
                if any(dom == d or dom.endswith("." + d) for d in allowed)
                else (
                    f"\n⚠️ `{dom}` isn't in `shopping.allowed_domains`, so price checks will be skipped until you "
                    "add it (only add retailers whose terms allow automated price checks)."
                )
            )
            return Reply(
                f"👀 Watching #{p.id} {B.link(url, dom)}"
                f"{' — alert at ' + B.money(target) if target else ''}. Checked on the next watch run.{note}"
            )
        query = re.sub(r"\s+", " ", text)[:300]
        if len(query) < 3:
            return Reply("Give me a product name or URL.")
        p = Product(query=query, target_price=target, added_by=user_id)
        s.add(p)
        s.flush()
        return Reply(
            f"🔎 Watching for “{B.esc(query)}”{' under ' + B.money(target) if target else ''} "
            f"in deal feeds (#{p.id})."
        )


# ============================================================================ /topics


def topics_command(platform: Platform, user_id: str, text: str) -> Reply:
    if (denied := authorized(platform, user_id)) is not None:
        return denied
    spec = platform.registry.snapshot.specs.get("news")
    if not spec:
        return Reply("The news agent isn't registered.")
    topics = spec.config.get("topics", [])
    lines = []
    for t in topics:
        kw = ", ".join(t.get("keywords", [])[:8])
        ex = f" · excludes: {', '.join(t.get('exclude', [])[:4])}" if t.get("exclude") else ""
        lines.append(f"• *{B.esc(t['name'])}* (weight {t.get('weight', 1.0)}) — {B.esc(kw)}{B.esc(ex)}")
    return Reply(
        "News topics",
        [
            B.header("🗂️ News topics"),
            B.section("\n".join(lines)[:2900]),
            B.context("Edit `config/agents/news.yaml`; changes apply on the next run."),
        ],
    )
