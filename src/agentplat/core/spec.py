"""The agent manifest: ``config/agents/<id>.yaml`` validated into ``AgentSpec``.

Adding an agent = one YAML file + one importable class named by ``entrypoint``.
The orchestrator never changes.
"""

from __future__ import annotations

from typing import Any

from apscheduler.triggers.cron import CronTrigger
from pydantic import BaseModel, Field, field_validator


class ScheduleSpec(BaseModel):
    cron: str
    name: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)

    @field_validator("cron")
    @classmethod
    def _valid_cron(cls, v: str) -> str:
        CronTrigger.from_crontab(v)  # raises ValueError on bad syntax
        return v


class BudgetSpec(BaseModel):
    max_llm_calls: int = 5
    max_tokens: int = 40_000
    timeout_s: int = 600


class RetrySpec(BaseModel):
    max_attempts: int = Field(2, ge=1, le=5)
    backoff_s: float = 20.0


class LLMSpec(BaseModel):
    # task name -> route name in providers.yaml (cheap, strong, ...)
    tasks: dict[str, str] = Field(default_factory=dict)
    # If false, the gateway refuses providers that may train on prompts.
    allow_training_providers: bool = True
    # If true, the agent handles private data: only providers marked
    # private_ok are eligible, regardless of the flag above.
    private_data: bool = False


class AgentSpec(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{1,40}$")
    name: str
    objective: str
    entrypoint: str = Field(description="module.path:ClassName")
    enabled: bool = True
    schedules: list[ScheduleSpec] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    budget: BudgetSpec = Field(default_factory=BudgetSpec)
    retry: RetrySpec = Field(default_factory=lambda: RetrySpec(max_attempts=2))
    llm: LLMSpec = Field(default_factory=LLMSpec)
    # purpose -> channel key from platform.yaml, e.g. {digest: ai_news}
    notify: dict[str, str] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)
