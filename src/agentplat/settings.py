"""Process settings from the environment, and YAML config loading.

Two layers, deliberately separate:

* ``Settings`` - secrets and deployment knobs, from environment variables
  (``.env`` locally). Nothing secret ever lives in YAML or git.
* ``config/*.yaml`` - behaviour: agents, schedules, topics, providers,
  channels. Re-read on every agent run, so edits apply without a restart.
  ``${VAR}`` / ``${VAR:-default}`` placeholders are filled from the
  environment, which is how channel IDs reach the YAML without being
  committed.
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    database_url: str = "sqlite:///./data/agentplat.db"
    config_dir: Path = Path("./config")
    data_dir: Path = Path("./data")
    plugins_dir: Path = Path("./plugins")

    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"

    http_host: str = "127.0.0.1"
    http_port: int = 8080
    dashboard_user: str = "admin"
    dashboard_password: SecretStr | None = None

    scheduler_enabled: bool = True
    slack_socket_enabled: bool = True

    slack_bot_token: SecretStr | None = None
    slack_app_token: SecretStr | None = None

    money_api_url: str | None = None
    money_api_token: SecretStr | None = None

    @field_validator(
        "dashboard_password",
        "slack_bot_token",
        "slack_app_token",
        "money_api_url",
        "money_api_token",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, v: Any) -> Any:
        # `KEY=` in .env means "not configured", never "configured as an empty string".
        return None if isinstance(v, str) and not v.strip() else v

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "backups").mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


# ---------------------------------------------------------------------------
# YAML loading with environment interpolation
# ---------------------------------------------------------------------------

_VAR = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")


def _interpolate(value: Any) -> Any:
    if isinstance(value, str):
        return _VAR.sub(lambda m: os.environ.get(m.group(1), m.group(2) or ""), value)
    if isinstance(value, list):
        return [_interpolate(v) for v in value]
    if isinstance(value, dict):
        return {k: _interpolate(v) for k, v in value.items()}
    return value


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top level must be a mapping")
    return _interpolate(data)


# ---------------------------------------------------------------------------
# platform.yaml
# ---------------------------------------------------------------------------


class SlackConfig(BaseModel):
    channels: dict[str, str] = Field(default_factory=dict)
    allowed_user_ids: list[str] = Field(default_factory=list)
    max_alerts_per_agent_per_day: int = 5


class AlertConfig(BaseModel):
    consecutive_failures: int = 2


class RetentionConfig(BaseModel):
    executions_days: int = 90
    events_days: int = 30
    llm_calls_days: int = 90
    notifications_days: int = 90
    news_days: int = 120
    deals_days: int = 60
    price_points_days: int = 730
    llm_cache_hours: int = 72


class BackupConfig(BaseModel):
    cron: str = "30 3 * * *"
    keep: int = 14


class PlatformConfig(BaseModel):
    timezone: str = "Asia/Kolkata"
    workers: int = 2
    slack: SlackConfig = Field(default_factory=SlackConfig)
    alerts: AlertConfig = Field(default_factory=AlertConfig)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
    backup: BackupConfig = Field(default_factory=BackupConfig)
    http: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def load(cls, config_dir: Path) -> PlatformConfig:
        path = config_dir / "platform.yaml"
        raw = load_yaml(path) if path.exists() else {}
        slack = raw.get("slack") or {}
        ids = slack.get("allowed_user_ids")
        if isinstance(ids, str):
            slack["allowed_user_ids"] = [x.strip() for x in ids.split(",") if x.strip()]
        return cls.model_validate(raw)
