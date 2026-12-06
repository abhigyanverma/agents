"""Outbound notifications to Slack, with history, de-duplication and alert rate limits.

Every message is stored (text + Block Kit payload + delivery status) before
and after delivery, so the dashboard can show exactly what each agent sent.
Without a Slack token the platform runs in *dry-run*: messages are recorded
with status ``dry_run`` and visible in the dashboard, nothing is sent.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from agentplat.core.observability import redact
from agentplat.db.models import Notification

if TYPE_CHECKING:
    from slack_sdk import WebClient

    from agentplat.core.agent import AgentContext
    from agentplat.core.platform import Platform

log = logging.getLogger(__name__)
MAX_BLOCKS = 50  # Slack hard limit per message


class Notifier:
    def __init__(self, platform: Platform, client: WebClient | None = None) -> None:
        self.platform = platform
        self._client = client
        if self._client is None and platform.settings.slack_bot_token:
            from slack_sdk import WebClient
            from slack_sdk.http_retry.builtin_handlers import (
                ConnectionErrorRetryHandler,
                RateLimitErrorRetryHandler,
            )

            self._client = WebClient(
                token=platform.settings.slack_bot_token.get_secret_value(),
                timeout=20,
                retry_handlers=[
                    RateLimitErrorRetryHandler(max_retry_count=2),
                    ConnectionErrorRetryHandler(max_retry_count=2),
                ],
            )

    @property
    def live(self) -> bool:
        return self._client is not None

    def channel_id(self, key: str) -> str | None:
        return self.platform.config.slack.channels.get(key) or None

    def _alerts_today(self, agent_id: str) -> int:
        start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        with self.platform.db.session() as s:
            return int(
                s.scalar(
                    select(func.count())
                    .select_from(Notification)
                    .where(
                        Notification.agent_id == agent_id,
                        Notification.kind == "alert",
                        Notification.status.in_(("sent", "dry_run")),
                        Notification.ts >= start,
                    )
                )
                or 0
            )

    def send(
        self,
        *,
        agent_id: str,
        channel_key: str,
        text: str,
        blocks: list[dict[str, Any]] | None = None,
        kind: str = "digest",
        execution_id: str | None = None,
        dedupe_key: str | None = None,
        ctx: AgentContext | None = None,
    ) -> Notification:
        blocks = (blocks or [])[:MAX_BLOCKS]
        channel = self.channel_id(channel_key)

        with self.platform.db.session() as s:
            if dedupe_key:
                prior = s.scalar(select(Notification).where(Notification.dedupe_key == dedupe_key))
                if prior and prior.status in ("sent", "dry_run"):
                    self.platform.metrics.notifications.labels(agent_id, channel_key, "duplicate").inc()
                    return prior
                if prior:  # previous attempt failed: retry delivery on the same record
                    s.delete(prior)
                    s.flush()
            status = "pending"
            if kind == "alert":
                limit = self.platform.config.slack.max_alerts_per_agent_per_day
                if self._alerts_today(agent_id) >= limit:
                    status = "suppressed"
            note = Notification(
                agent_id=agent_id,
                execution_id=execution_id,
                kind=kind,
                channel_key=channel_key,
                channel_id=channel,
                status=status,
                dedupe_key=dedupe_key,
                text=text[:3000],
                blocks=blocks,
            )
            s.add(note)
            try:
                s.flush()
            except IntegrityError:  # concurrent duplicate
                s.rollback()
                return s.scalar(select(Notification).where(Notification.dedupe_key == dedupe_key))  # type: ignore[return-value]
            note_id = note.id

        if status == "suppressed":
            return self._finish(note_id, "suppressed", None, f"over {kind} limit for today", ctx, channel_key)
        if not self.live or not channel:
            reason = "Slack not configured" if not self.live else f"no channel id for '{channel_key}'"
            return self._finish(note_id, "dry_run", None, reason, ctx, channel_key)
        try:
            assert self._client is not None
            resp = self._client.chat_postMessage(
                channel=channel,
                text=text[:3000],
                blocks=blocks or None,
                unfurl_links=False,
                unfurl_media=False,
            )
            return self._finish(note_id, "sent", resp.get("ts"), None, ctx, channel_key)
        except Exception as e:  # SlackApiError, network
            log.warning("slack delivery failed: %s", e)
            return self._finish(note_id, "failed", None, redact(str(e))[:500], ctx, channel_key)

    def _finish(
        self,
        note_id: str,
        status: str,
        ts: str | None,
        error: str | None,
        ctx: AgentContext | None,
        channel_key: str,
    ) -> Notification:
        with self.platform.db.session() as s:
            note = s.get(Notification, note_id)
            assert note is not None
            note.status, note.slack_ts, note.error = status, ts, error
            s.flush()
            s.expunge(note)
        self.platform.metrics.notifications.labels(note.agent_id, channel_key, status).inc()
        if ctx:
            ctx.event(
                "notify",
                f"{note.kind} → #{channel_key}",
                "error" if status == "failed" else "ok",
                delivery=status,
                notification_id=note_id,
                error=error,
            )
            if status in ("sent", "dry_run"):
                ctx.count("notified")
        return note

    def ops(
        self,
        text: str,
        *,
        dedupe_key: str | None = None,
        blocks: list[dict[str, Any]] | None = None,
        agent_id: str = "platform",
    ) -> Notification:
        return self.send(
            agent_id=agent_id, channel_key="ops", text=text, blocks=blocks, kind="ops", dedupe_key=dedupe_key
        )

    def ephemeral_client(self) -> WebClient | None:
        return self._client


class BoundNotifier:
    """What an agent sees: purposes mapped to channels by its manifest."""

    def __init__(
        self, notifier: Notifier, ctx_agent_id: str, execution_id: str, purposes: dict[str, str]
    ) -> None:
        self._n = notifier
        self._agent = ctx_agent_id
        self._exec = execution_id
        self._purposes = purposes
        self.ctx: AgentContext | None = None

    def __call__(
        self,
        purpose: str,
        text: str,
        blocks: list[dict[str, Any]] | None = None,
        *,
        kind: str = "digest",
        dedupe_key: str | None = None,
    ) -> Notification:
        channel_key = self._purposes.get(purpose, purpose)
        return self._n.send(
            agent_id=self._agent,
            channel_key=channel_key,
            text=text,
            blocks=blocks,
            kind=kind,
            execution_id=self._exec,
            dedupe_key=dedupe_key,
            ctx=self.ctx,
        )
