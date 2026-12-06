"""Exception taxonomy. ``retryable`` decides whether the runtime tries again."""

from __future__ import annotations


class AgentPlatError(Exception):
    retryable = False


class ConfigError(AgentPlatError):
    """Invalid YAML/config. Never retried: the next attempt would fail identically."""


class ToolNotAllowed(AgentPlatError):
    """An agent asked for a tool outside its allowlist."""


class BudgetExceeded(AgentPlatError):
    """Per-execution LLM call/token budget exhausted."""


class ExecutionTimeout(AgentPlatError):
    """The cooperative deadline for an execution passed."""


class LLMUnavailable(AgentPlatError):
    """Every eligible model failed or is unavailable. Agents should degrade, not crash."""

    retryable = True


class PrivacyViolation(AgentPlatError):
    """Private data was about to reach a provider not cleared for it."""


class FetchError(AgentPlatError):
    retryable = True

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class FetchBlocked(AgentPlatError):
    """robots.txt, a CAPTCHA, 401/403 or an SSRF rule said no. Respected, never retried."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class SourceUnavailable(AgentPlatError):
    """A data source (e.g. the Money app) could not provide data. Never fabricate in response."""

    retryable = True
