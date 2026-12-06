"""Slash commands, button actions, permission checks, idempotency and the notifier."""

from __future__ import annotations

from sqlalchemy import select

from agentplat.db.models import Notification, Product, ReadingItem
from agentplat.notify import commands as C
from tests.conftest import FakeSlack

ME = "U_ME"


def test_unauthorised_users_are_refused(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make_platform()
    for fn in (C.agents_command, C.reading_command, C.watchlist_command, C.watch_command, C.topics_command):
        r = fn(p, "U_STRANGER", "")
        assert "not authorised" in r.text and "U_STRANGER" in r.text
    assert "SLACK_ALLOWED_USER_IDS is empty" in C.agents_command(make_platform(allowed_users=""), ME, "").text


def test_agents_status_pause_resume_history(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make_platform()
    status = C.agents_command(p, ME, "status")
    text = str(status.blocks)
    assert all(a in text for a in ("news", "shopping", "finance", "reading"))
    assert "Paused" in C.agents_command(p, ME, "pause news").text
    assert p.health.agent("news").status == "paused"
    assert "Can't run" in C.agents_command(p, ME, "run news").text
    assert "Resumed" in C.agents_command(p, ME, "resume new").text  # prefix match
    assert "Unknown agent" in C.agents_command(p, ME, "pause nope").text
    assert "No executions" in C.agents_command(p, ME, "history reading").text


def test_agents_run_queues_execution(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make_platform(money=False)
    r = C.agents_command(p, ME, "run finance daily")
    assert "queued" in r.text
    p.runtime.pool.shutdown(wait=True)
    assert "finance" in str(C.agents_command(p, ME, "history finance").blocks)


def test_watch_url_with_target_and_remove(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make_platform()
    r = C.watch_command(p, ME, "https://www.croma.com/sony-lens/p/123 under ₹45k")
    assert "Watching #" in r.text and "45,000" in r.text and "isn't in" not in r.text
    with p.db.session() as s:
        prod = s.scalar(select(Product))
    assert prod.target_price == 45000 and prod.retailer == "croma.com"
    assert "isn't in" in C.watch_command(p, ME, "https://www.amazon.in/dp/B0X").text
    assert "Can't watch" in C.watch_command(p, ME, "http://10.20.30.40:3001/api/agent/portfolio").text
    assert "Removed" in C.watch_command(p, ME, f"remove #{prod.id}").text
    q = C.watch_command(p, ME, "Garmin Edge 840 below 35000")
    assert "Garmin Edge 840" in q.text and "35,000" in q.text
    wl = C.watchlist_command(p, ME, "")
    assert "Garmin Edge 840" in str(wl.blocks) and "croma" not in str(wl.blocks)


def test_topics_lists_configured_topics(make_platform) -> None:  # type: ignore[no-untyped-def]
    r = C.topics_command(make_platform(), ME, "")
    assert "Agents &amp; protocols" in str(r.blocks)


def test_reading_commands_and_actions(make_platform) -> None:  # type: ignore[no-untyped-def]
    from datetime import date

    p = make_platform()
    assert "No recommendation yet" in C.reading_command(p, ME, "").text
    with p.db.session() as s:
        it = ReadingItem(
            url="https://arxiv.org/abs/1",
            url_hash="h1",
            title="Paper",
            source="arXiv",
            kind="paper",
            status="recommended",
            recommended_on=date.today(),
            topics=["AI agents"],
        )
        s.add(it)
        s.flush()
        item_id = it.id
    assert "Today's read" in C.reading_command(p, ME, "").text
    assert "saved for later" in C.reading_command(p, ME, "save").text
    assert "Paper" in str(C.reading_command(p, ME, "backlog").blocks)
    assert "Marked as read" in C.reading_action(p, ME, "reading_done", str(item_id)).text
    assert "not authorised" in C.reading_action(p, "U_X", "reading_done", str(item_id)).text


def test_inbound_idempotency(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make_platform()
    assert C.first_delivery(p, "cmd:trigger-1", ME, "/agents") is True
    assert C.first_delivery(p, "cmd:trigger-1", ME, "/agents") is False


def test_notifier_dry_run_without_slack(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make_platform(slack=None)
    n = p.notifier.send(agent_id="x", channel_key="ai_news", text="hi")
    assert n.status == "dry_run" and n.error == "Slack not configured"


def test_notifier_dedupe_and_missing_channel(make_platform) -> None:  # type: ignore[no-untyped-def]
    slack = FakeSlack()
    p = make_platform(slack=slack)
    a = p.notifier.send(agent_id="x", channel_key="ai_news", text="hi", dedupe_key="k1")
    b = p.notifier.send(agent_id="x", channel_key="ai_news", text="hi", dedupe_key="k1")
    assert a.status == "sent" and b.id == a.id and len(slack.messages) == 1
    assert p.notifier.send(agent_id="x", channel_key="nowhere", text="hi").status == "dry_run"


def test_alert_rate_limit(make_platform) -> None:  # type: ignore[no-untyped-def]
    slack = FakeSlack()
    p = make_platform(slack=slack)
    statuses = [
        p.notifier.send(agent_id="x", channel_key="deals", text=f"a{i}", kind="alert").status
        for i in range(7)
    ]
    assert statuses.count("sent") == 5 and statuses.count("suppressed") == 2


def test_failed_delivery_is_recorded_and_retryable(make_platform) -> None:  # type: ignore[no-untyped-def]
    slack = FakeSlack(fail=True)
    p = make_platform(slack=slack)
    n = p.notifier.send(agent_id="x", channel_key="ai_news", text="hi", dedupe_key="k2")
    assert n.status == "failed" and "slack is down" in n.error
    slack.fail = False
    assert p.notifier.send(agent_id="x", channel_key="ai_news", text="hi", dedupe_key="k2").status == "sent"
    with p.db.session() as s:
        assert len(list(s.scalars(select(Notification).where(Notification.dedupe_key == "k2")))) == 1
