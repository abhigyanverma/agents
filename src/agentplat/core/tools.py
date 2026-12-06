"""Tool registry.

A tool is a plain function ``fn(ctx, **kwargs)``. Tools are registered
globally by name; each agent's manifest lists the subset it may call, and
``AgentContext.tool()`` enforces that list and records every call as a span.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from agentplat.core.errors import ConfigError

ToolFn = Callable[..., Any]


@dataclass(frozen=True)
class ToolInfo:
    name: str
    fn: ToolFn
    description: str
    private: bool  # returns private data (finance) - shown in the dashboard


_TOOLS: dict[str, ToolInfo] = {}


def tool(name: str, description: str, *, private: bool = False) -> Callable[[ToolFn], ToolFn]:
    def deco(fn: ToolFn) -> ToolFn:
        if name in _TOOLS and _TOOLS[name].fn is not fn:
            raise ConfigError(f"tool '{name}' registered twice")
        _TOOLS[name] = ToolInfo(name, fn, description, private)
        return fn

    return deco


class ToolRegistry:
    def __init__(self) -> None:
        import agentplat.tools  # noqa: F401  (registers built-in tools)

    def get(self, name: str) -> ToolFn:
        if name not in _TOOLS:
            raise ConfigError(f"unknown tool '{name}'")
        return _TOOLS[name].fn

    def all(self) -> list[ToolInfo]:
        return sorted(_TOOLS.values(), key=lambda t: t.name)
