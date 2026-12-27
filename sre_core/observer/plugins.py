"""A product's observer plugin: read-only views and gauges only this product has (pack observer.plugins).

The plugin file lives inside the pack directory and defines register(registry). It may add a collector (a read-only
view the observer serves at /v1/<name>, redacted) and a metric (a gauge exported on /metrics). Remediation is
HolmesGPT's (its upstream tools), so a plugin registers no executor or gate. Standard library only.
"""

from __future__ import annotations

import importlib.util
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


class PluginError(ValueError):
    pass


@dataclass
class Registry:
    collectors: dict[str, Callable[[], Any]] = field(default_factory=dict)   # /v1/<name>
    metrics: dict[str, Any] = field(default_factory=dict)                      # <metric_prefix>_<name>

    def collector(self, name: str, fn: Callable[[], Any]) -> None:
        """A read-only view of the product's own state, served by the observer at /v1/<name> (redacted)."""
        if not re.fullmatch(r"[a-z][a-z0-9-]{1,30}", name) or name in self.collectors:
            raise PluginError(f"collector name {name!r} is invalid or already registered")
        self.collectors[name] = fn

    def metric(self, name: str, fn: Callable[[], float], help_: str) -> None:
        """A product value the observer exports as <metric_prefix>_<name> (a gauge) on /metrics."""
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,60}", name) or name in self.metrics:
            raise PluginError(f"metric name {name!r} is invalid or already registered")
        self.metrics[name] = (fn, help_)

    def __getattr__(self, name: str) -> Any:
        if name in ("executor", "gate", "setting", "card_line"):
            raise PluginError(f"registry.{name} was removed in sre-core 3.0: remediation is HolmesGPT's own "
                              "(docs/MIGRATION-3.0.md)")
        raise AttributeError(name)


def load(pack_dir: Path, rel: str, registry: Registry) -> None:
    """Load the product's plugin file (inside its pack directory only) and call its register(registry)."""
    base = pack_dir.resolve()
    path = (pack_dir / rel).resolve()
    if base not in path.parents or not path.is_file() or path.suffix != ".py":
        raise PluginError(f"plugins must be a .py file inside the pack directory: {rel}")
    spec = importlib.util.spec_from_file_location(f"sre_pack_plugins_{abs(hash(str(path)))}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    reg = getattr(mod, "register", None)
    if not callable(reg):
        raise PluginError(f"{rel}: defines no register(registry)")
    reg(registry)
