"""Agent registry: discovers manifests in ``config/agents`` and resolves their classes.

Manifests are re-read on demand (cheap: a handful of small YAML files), so a
config edit takes effect at the next run without restarting anything. A
broken manifest is reported, not fatal: other agents keep running.
"""

from __future__ import annotations

import hashlib
import importlib
import logging
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from agentplat.core.agent import Agent
from agentplat.core.errors import ConfigError
from agentplat.core.spec import AgentSpec
from agentplat.settings import load_yaml

log = logging.getLogger(__name__)


@dataclass
class RegistrySnapshot:
    specs: dict[str, AgentSpec] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)  # file -> message
    fingerprint: str = ""


class AgentRegistry:
    def __init__(self, config_dir: Path, plugins_dir: Path | None = None) -> None:
        self.agents_dir = config_dir / "agents"
        self._lock = threading.Lock()
        self._snapshot = RegistrySnapshot()
        if plugins_dir and plugins_dir.exists() and str(plugins_dir.resolve()) not in sys.path:
            sys.path.insert(0, str(plugins_dir.resolve()))
        self.reload()

    def reload(self) -> RegistrySnapshot:
        snap = RegistrySnapshot()
        digest = hashlib.sha256()
        files = sorted(self.agents_dir.glob("*.yaml")) if self.agents_dir.exists() else []
        for path in files:
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
            try:
                spec = AgentSpec.model_validate(load_yaml(path))
                if spec.id in snap.specs:
                    raise ConfigError(f"duplicate agent id '{spec.id}'")
                self._resolve(spec.entrypoint)  # fail early on bad import paths
                snap.specs[spec.id] = spec
            except (ValidationError, ConfigError, ImportError, AttributeError, ValueError) as e:
                snap.errors[path.name] = str(e)
                log.error("invalid agent manifest %s: %s", path.name, e)
        snap.fingerprint = digest.hexdigest()
        with self._lock:
            self._snapshot = snap
        return snap

    @property
    def snapshot(self) -> RegistrySnapshot:
        with self._lock:
            return self._snapshot

    def ids(self) -> list[str]:
        return sorted(self.snapshot.specs)

    def get(self, agent_id: str, *, fresh: bool = True) -> AgentSpec:
        snap = self.reload() if fresh else self.snapshot
        if agent_id not in snap.specs:
            raise ConfigError(f"unknown agent '{agent_id}'")
        return snap.specs[agent_id]

    def resolve_id(self, name: str) -> str | None:
        """Accept an id or a case-insensitive prefix/name, for Slack ergonomics."""
        name = name.strip().lower()
        specs = self.snapshot.specs
        if name in specs:
            return name
        matches = [i for i, s in specs.items() if i.startswith(name) or s.name.lower().startswith(name)]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _resolve(entrypoint: str) -> type[Agent]:
        module_name, _, cls_name = entrypoint.partition(":")
        if not cls_name:
            raise ConfigError(f"entrypoint '{entrypoint}' must look like 'module.path:ClassName'")
        cls = getattr(importlib.import_module(module_name), cls_name)
        if not (isinstance(cls, type) and issubclass(cls, Agent)):
            raise ConfigError(f"{entrypoint} is not an Agent subclass")
        return cls

    def instantiate(self, spec: AgentSpec) -> Agent:
        cls = self._resolve(spec.entrypoint)
        try:
            return cls(spec)
        except ValidationError as e:
            raise ConfigError(f"{spec.id}: invalid config: {e}") from e
