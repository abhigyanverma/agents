"""Slack interactivity over Socket Mode (ADR 0004).

Socket Mode opens an *outbound* WebSocket to Slack, so the platform needs no
public Request URL, no inbound port and no tunnel hostname - identical on the
laptop and the Pi. Authenticity comes from the app-level token (only Slack
can deliver envelopes on that socket), replacing HTTP signature checks.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

from agentplat.notify import commands as C

if TYPE_CHECKING:
    from agentplat.core.platform import Platform

log = logging.getLogger(__name__)

COMMANDS: dict[str, Callable[..., C.Reply]] = {
    "/agents": C.agents_command,
    "/reading": C.reading_command,
    "/watchlist": C.watchlist_command,
    "/watch": C.watch_command,
    "/topics": C.topics_command,
}


class SlackApp:
    def __init__(self, platform: Platform) -> None:
        s = platform.settings
        assert s.slack_bot_token and s.slack_app_token
        self.platform = platform
        self.app = App(token=s.slack_bot_token.get_secret_value(), process_before_response=True)
        self.handler = SocketModeHandler(self.app, s.slack_app_token.get_secret_value())
        self._register()

    @property
    def connected(self) -> bool:
        try:
            return bool(self.handler.client.is_connected())
        except Exception:
            return False

    def start(self) -> None:
        self.handler.connect()  # non-blocking; the SDK runs its own threads
        log.info("Slack Socket Mode connected")

    def stop(self) -> None:
        try:
            self.handler.close()
        except Exception:
            log.debug("socket close failed", exc_info=True)

    def _register(self) -> None:
        platform = self.platform

        for name, fn in COMMANDS.items():

            def make(handler: Callable[..., C.Reply], cmd: str) -> Callable[..., None]:
                def on_command(ack: Any, command: dict[str, Any], respond: Any) -> None:
                    ack()
                    key = f"cmd:{command.get('trigger_id') or command.get('command')}"
                    if not C.first_delivery(platform, key, command.get("user_id"), cmd):
                        return
                    try:
                        reply = handler(platform, command.get("user_id", ""), command.get("text", ""))
                    except Exception:
                        log.exception("command %s failed", cmd)
                        reply = C.Reply("Something went wrong; the error is in the platform logs.")
                    respond(
                        text=reply.text,
                        blocks=reply.blocks or None,
                        response_type="in_channel" if reply.public else "ephemeral",
                    )

                return on_command

            self.app.command(name)(make(fn, name))

        def on_reading_action(ack: Any, body: dict[str, Any], action: dict[str, Any], respond: Any) -> None:
            ack()
            user = (body.get("user") or {}).get("id", "")
            key = f"act:{action.get('action_id')}:{action.get('value')}:{user}:{action.get('action_ts')}"
            if not C.first_delivery(platform, key, user, "action"):
                return
            reply = C.reading_action(platform, user, action["action_id"], action.get("value", ""))
            respond(text=reply.text, response_type="ephemeral", replace_original=False)

        for aid in ("reading_done", "reading_save", "reading_dismiss"):
            self.app.action(aid)(on_reading_action)

        @self.app.event("app_mention")
        def on_mention(event: dict[str, Any], say: Any) -> None:
            say(
                text="Hi! Try `/agents status`, `/reading`, `/watchlist` or `/topics`.",
                thread_ts=event.get("ts"),
            )

        @self.app.error
        def on_error(error: Exception, body: dict[str, Any]) -> None:
            log.error("slack handler error: %s", error)
