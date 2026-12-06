# Adding an agent

An agent is **one YAML manifest plus one Python class**. The scheduler, runtime, dashboard,
metrics and Slack commands pick it up automatically.

## 1. The class (`plugins/weather.py`, or a package under `src/agentplat/agents/`)

```python
from datetime import date

from pydantic import BaseModel

from agentplat.core.agent import Agent, AgentContext, AgentOutput, RunParams
from agentplat.core.errors import BudgetExceeded, LLMUnavailable
from agentplat.core.text import sanitize_untrusted


class WeatherConfig(BaseModel):          # validated from the manifest's `config:` block
    feed_url: str = "https://example.org/forecast.xml"


class Summary(BaseModel):                # structured LLM output: the only shape the model can fill
    text: str


class WeatherAgent(Agent[WeatherConfig]):
    config_model = WeatherConfig
    params_model = RunParams             # or your own subclass for --param / mode

    def run(self, ctx: AgentContext, params: RunParams) -> AgentOutput:
        items = ctx.tool("rss")(url=self.config.feed_url)       # allowlisted, traced
        ctx.count("items", len(items))
        if not items:
            return AgentOutput(summary="Nothing today.")
        data = "\n".join(sanitize_untrusted(i["title"], 200) for i in items[:10])
        degraded = False
        try:
            text = ctx.llm.structured(
                "summarise",
                "Summarise this forecast in one sentence.",
                f"<<<DATA\n{data}\nDATA>>>",     # untrusted web text goes inside the DATA block
                Summary,
            ).text
        except (LLMUnavailable, BudgetExceeded):
            text, degraded = items[0]["title"], True               # degrade, don't fail
        ctx.notify("digest", text, dedupe_key=f"weather:{date.today()}")
        return AgentOutput(summary=text, degraded=degraded, counters={"items": len(items)})
```

## 2. The manifest (`config/agents/weather.yaml`)

```yaml
id: weather
name: Weather
objective: Morning forecast for my city
entrypoint: weather:WeatherAgent        # module:Class (plugins/ is on sys.path)
schedules:
  - cron: "30 6 * * *"
tools: [rss]                            # anything else raises ToolNotAllowed
budget: {max_llm_calls: 2, max_tokens: 4000, timeout_s: 120}
retry: {max_attempts: 2, backoff_s: 30}
llm:
  tasks: {summarise: cheap}             # task → route in providers.yaml
  allow_training_providers: true        # false = skip providers that may train on prompts
  private_data: false                   # true = only private_ok providers (none by default)
notify:
  digest: briefing                      # purpose → channel key in platform.yaml
config:
  feed_url: https://example.org/forecast.xml
```

Then run `agentplat check-config`, then `agentplat run weather`. The new agent appears on
the dashboard and in `/agents`.

## Rules the platform enforces for you

- Tools outside `tools:` raise an error, and every call is traced.
- LLM calls beyond `budget` raise `BudgetExceeded`. If no model is available, you get
  `LLMUnavailable`. Catch it and return `AgentOutput(degraded=True, ...)` to degrade
  gracefully, as the news agent does.
- Raise `SourceUnavailable` or `FetchError` for retryable problems. Other `AgentPlatError`
  subclasses fail fast.
- HTTP goes through `ctx.platform.http`, which applies the SSRF guard, robots.txt, the
  User-Agent and rate spacing.
- Write a test using the `make_platform` fixture in `tests/conftest.py`. HTTP, LLM and Slack
  are mock transports there.
