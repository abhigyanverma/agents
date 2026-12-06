"""The adding-an-agent guide's code must actually work: run it as a plugin."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import httpx

from tests.conftest import REPO, FakeSlack, chat_response, rss

DOC = (REPO / "docs" / "adding-an-agent.md").read_text()


def blocks(lang: str) -> list[str]:
    return re.findall(rf"```{lang}\n(.*?)```", DOC, flags=re.S)


def test_documented_agent_runs(make_platform) -> None:  # type: ignore[no-untyped-def]
    code, manifest = blocks("python")[0], blocks("yaml")[0]
    sys.modules.pop("weather", None)
    slack = FakeSlack()
    p = make_platform(
        use_repo_agents=False,
        plugins={"weather": code},
        agents={"weather": manifest},
        http=lambda r: httpx.Response(
            200, text=rss([{"title": "Rain at 4pm", "link": "https://w.example/1"}])
        ),
        llm=lambda r: chat_response({"text": "Expect rain this afternoon."}),
        slack=slack,
    )
    exec_id = p.runtime.run_sync("weather", "test")
    from agentplat.db.models import Execution

    with p.db.session() as s:
        ex = s.get(Execution, exec_id)
        assert ex.status == "success", ex.error
        assert ex.llm_calls == 1 and ex.counters["items"] == 1
    assert slack.messages[0]["channel"] == "C_BRIEFING"
    assert slack.messages[0]["text"] == "Expect rain this afternoon."
    assert Path(p.settings.plugins_dir, "weather.py").exists()
