"""Composition root: builds and owns every shared service.

The web app, the CLI and the tests all create a ``Platform``; nothing else
constructs services, which keeps wiring in one place.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx

from agentplat.core.health import HealthService
from agentplat.core.http import SafeHttp
from agentplat.core.maintenance import Maintenance
from agentplat.core.observability import Metrics, configure_otel
from agentplat.core.registry import AgentRegistry
from agentplat.core.runtime import Runtime
from agentplat.core.scheduler import Scheduler
from agentplat.core.tools import ToolRegistry
from agentplat.db.models import AgentState, Base
from agentplat.db.session import Database
from agentplat.llm.gateway import LLMGateway
from agentplat.notify.notifier import Notifier
from agentplat.settings import PlatformConfig, Settings

if TYPE_CHECKING:
    from slack_sdk import WebClient

    from agentplat.notify.slack_app import SlackApp

log = logging.getLogger(__name__)


class Platform:
    def __init__(
        self,
        settings: Settings,
        *,
        http_transport: httpx.BaseTransport | None = None,
        llm_transport: httpx.BaseTransport | None = None,
        slack_client: WebClient | None = None,
        create_schema: bool = False,
    ) -> None:
        self.settings = settings
        settings.ensure_dirs()
        self.metrics = Metrics()
        self.config = PlatformConfig.load(settings.config_dir)
        self.db = Database(settings.database_url)
        if create_schema:
            Base.metadata.create_all(self.db.engine)
        allow_private = set()
        if settings.money_api_url:
            host = urlsplit(settings.money_api_url).hostname
            if host:
                allow_private.add(host)
        http_cfg = self.config.http
        self.http = SafeHttp(
            self.metrics,
            timeout_s=float(http_cfg.get("timeout_s", 20)),
            max_bytes=int(http_cfg.get("max_bytes", 3_000_000)),
            min_host_interval_s=float(http_cfg.get("min_host_interval_s", 1.0)),
            allow_private_hosts=allow_private,
            transport=http_transport,
        )
        self.tools = ToolRegistry()
        self.registry = AgentRegistry(settings.config_dir, settings.plugins_dir)
        self.llm = LLMGateway(settings.config_dir, self.db, self.metrics, transport=llm_transport)
        self.notifier = Notifier(self, client=slack_client)
        self.health = HealthService(self)
        self.maintenance = Maintenance(self)
        self.runtime = Runtime(self, workers=self.config.workers)
        self.scheduler: Scheduler | None = None
        self.slack_app: SlackApp | None = None
        configure_otel()

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self.settings.scheduler_enabled:
            self.scheduler = Scheduler(self)
            self.scheduler.start()
        if (
            self.settings.slack_socket_enabled
            and self.settings.slack_app_token
            and self.settings.slack_bot_token
        ):
            from agentplat.notify.slack_app import SlackApp

            try:
                self.slack_app = SlackApp(self)
                self.slack_app.start()
            except Exception:
                log.exception("Slack Socket Mode failed to start; continuing without interactivity")
                self.slack_app = None
        elif self.settings.slack_socket_enabled:
            log.warning("Slack interactivity off: SLACK_BOT_TOKEN and SLACK_APP_TOKEN are both required")
        self.health.all()

    def stop(self) -> None:
        if self.scheduler:
            self.scheduler.shutdown()
        if self.slack_app:
            self.slack_app.stop()
        self.runtime.shutdown()
        self.http.close()

    # ------------------------------------------------------------------ operator actions
    def set_paused(self, agent_id: str, paused: bool, note: str | None = None) -> None:
        with self.db.session() as s:
            st = s.get(AgentState, agent_id)
            if not st:
                st = AgentState(agent_id=agent_id)
                s.add(st)
            st.paused = paused
            st.note = note
        self.health.refresh(agent_id)

    def set_disabled(self, agent_id: str, disabled: bool) -> None:
        with self.db.session() as s:
            st = s.get(AgentState, agent_id)
            if not st:
                st = AgentState(agent_id=agent_id)
                s.add(st)
            st.disabled = disabled
        self.health.refresh(agent_id)
