"""Provider/model/route registry loaded from ``config/providers.yaml``.

No model name or endpoint is hard-coded anywhere else. Agents ask for a
*route* ("cheap", "strong") per task; the route is an ordered fallback list.
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, Field, model_validator

from agentplat.settings import load_yaml


class ProviderConfig(BaseModel):
    base_url: str
    api_key_env: str
    # Free tiers of some providers may use prompts to improve their models.
    trains_on_data: bool = False
    # Cleared to receive private (e.g. financial) data. Default no for every
    # third party; only a self-hosted endpoint should ever set this.
    private_ok: bool = False
    timeout_s: float = 60.0
    extra_headers: dict[str, str] = Field(default_factory=dict)

    def api_key(self) -> str | None:
        return os.environ.get(self.api_key_env) or None


class ModelConfig(BaseModel):
    provider: str
    model: str
    rpm: int | None = None
    rpd: int | None = None
    max_output_tokens: int = 4096
    json_mode: bool = True
    input_cost_per_mtok: float = 0.0
    output_cost_per_mtok: float = 0.0
    enabled: bool = True


class LLMRegistry(BaseModel):
    providers: dict[str, ProviderConfig]
    models: dict[str, ModelConfig]
    routes: dict[str, list[str]]
    cache_ttl_hours: int = 72

    @model_validator(mode="after")
    def _check_refs(self) -> LLMRegistry:
        for mid, m in self.models.items():
            if m.provider not in self.providers:
                raise ValueError(f"model '{mid}' references unknown provider '{m.provider}'")
        for route, ids in self.routes.items():
            for mid in ids:
                if mid not in self.models:
                    raise ValueError(f"route '{route}' references unknown model '{mid}'")
        return self

    @classmethod
    def load(cls, config_dir: Path) -> LLMRegistry:
        return cls.model_validate(load_yaml(config_dir / "providers.yaml"))
