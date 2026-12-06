"""Shared fixtures: an isolated Platform per test with mock HTTP, LLM and Slack transports."""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentplat.core.platform import Platform
from agentplat.settings import Settings

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"


class FakeSlack:
    """Stands in for slack_sdk.WebClient."""

    def __init__(self, fail: bool = False) -> None:
        self.messages: list[dict[str, Any]] = []
        self.fail = fail

    def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("slack is down")
        self.messages.append(kwargs)
        return {"ok": True, "ts": f"{len(self.messages)}.000"}


def rss(items: list[dict[str, str]], title: str = "Feed") -> str:
    entries = "".join(
        f"<item><title>{i['title']}</title><link>{i['link']}</link>"
        f"<description>{i.get('desc', '')}</description><pubDate>{i.get('date', 'Sun, 06 Dec 2026 06:00:00 GMT')}</pubDate>"
        f"<guid>{i['link']}</guid></item>"
        for i in items
    )
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>{title}</title>{entries}</channel></rss>'


def chat_response(content: Any, tin: int = 100, tout: int = 50) -> httpx.Response:
    text = content if isinstance(content, str) else json.dumps(content)
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": tin, "completion_tokens": tout},
        },
    )


def llm_echo_handler(request: httpx.Request) -> httpx.Response:
    """A plausible LLM: answers each known task schema from the ids in the prompt."""
    body = json.loads(request.content)
    system = body["messages"][0]["content"]
    user = body["messages"][-1]["content"]
    if "daily briefing" in system:
        ids = [int(x) for x in re.findall(r"\[id=(\d+)\]", user)]
        return chat_response(
            {
                "overview": "Busy day in AI.",
                "stories": [
                    {
                        "id": i,
                        "headline": f"Headline {i}",
                        "summary": f"Summary for story {i}.",
                        "why_it_matters": "It matters.",
                        "claim_type": "announcement",
                    }
                    for i in ids
                ],
            }
        )
    if "weekly review" in system:
        ids = [int(x) for x in re.findall(r"\[id=(\d+)\]", user)]
        return chat_response(
            {
                "overview": "The week.",
                "themes": [{"title": "Theme A", "summary": "Things happened.", "story_ids": ids[:3]}],
            }
        )
    if "technical previews" in system:
        return chat_response(
            {
                "problem": "P",
                "method": "M",
                "key_findings": "F",
                "limitations": "L",
                "implications": "I",
                "why_read": "Because.",
                "difficulty": "advanced",
            }
        )
    return chat_response({"ok": True})


Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def make_platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Platform]:
    created: list[Platform] = []

    def _make(
        *,
        http: Handler | None = None,
        llm: Handler | None = None,
        agents: dict[str, str] | None = None,
        use_repo_agents: bool = True,
        plugins: dict[str, str] | None = None,
        slack: FakeSlack | None = None,
        keys: tuple[str, ...] = ("GROQ_API_KEY", "GEMINI_API_KEY"),
        allowed_users: str = "U_ME",
        channels: bool = True,
        money: bool = False,
        dashboard_password: str | None = None,
    ) -> Platform:
        cfg = tmp_path / "config"
        (cfg / "agents").mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / "config" / "platform.yaml", cfg / "platform.yaml")
        shutil.copy(REPO / "config" / "providers.yaml", cfg / "providers.yaml")
        if use_repo_agents:
            for f in (REPO / "config" / "agents").glob("*.yaml"):
                shutil.copy(f, cfg / "agents" / f.name)
        for name, text in (agents or {}).items():
            (cfg / "agents" / f"{name}.yaml").write_text(text)
        plug = tmp_path / "plugins"
        plug.mkdir(exist_ok=True)
        for name, text in (plugins or {}).items():
            (plug / f"{name}.py").write_text(text)
        for k in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY", "CLOUDFLARE_API_TOKEN"):
            monkeypatch.delenv(k, raising=False)
        for k in keys:
            monkeypatch.setenv(k, f"test-{k.lower()}")
        monkeypatch.setenv("SLACK_ALLOWED_USER_IDS", allowed_users)
        for key in ("BRIEFING", "AI_NEWS", "DEALS", "FINANCE", "READING", "OPS"):
            if channels:
                monkeypatch.setenv(f"SLACK_CHANNEL_{key}", f"C_{key}")
            else:
                monkeypatch.delenv(f"SLACK_CHANNEL_{key}", raising=False)
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            env="test",
            database_url=f"sqlite:///{tmp_path}/test.db",
            config_dir=cfg,
            data_dir=tmp_path / "data",
            plugins_dir=plug,
            scheduler_enabled=False,
            slack_socket_enabled=False,
            log_format="console",
            money_api_url="http://money.internal:3001" if money else None,
            money_api_token="money-test-token" if money else None,  # type: ignore[arg-type]
            dashboard_password=dashboard_password,  # type: ignore[arg-type]
        )
        p = Platform(
            settings,
            http_transport=httpx.MockTransport(http or (lambda r: httpx.Response(404))),
            llm_transport=httpx.MockTransport(llm or llm_echo_handler),
            slack_client=slack,  # type: ignore[arg-type]
            create_schema=True,
        )
        p.http.min_interval = 0  # no politeness sleeps in tests
        created.append(p)
        return p

    yield _make
    for p in created:
        p.stop()


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Backoff sleeps would make retry tests slow; make them instant."""
    import agentplat.core.http as h
    import agentplat.core.runtime as rt
    import agentplat.llm.gateway as g

    monkeypatch.setattr(h.time, "sleep", lambda s: None)
    monkeypatch.setattr(g.time, "sleep", lambda s: None)
    monkeypatch.setattr(rt.time, "sleep", lambda s: None)
