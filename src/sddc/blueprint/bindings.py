"""Logical-plugin-name → Python entrypoint resolver.

`bindings.yaml` is the single file that maps the logical implementation
strings authors put in node-type/blueprint YAML (e.g.
`sddc-hardware.supermicro.configure`) to actual Python callables under
`sddc.blueprint.plugins.*`. Blueprints contain ZERO `python:` strings.

When the platform later runs against a real DAP/Cloudify Orchestrator
with a plugin wagon, the wagon's `plugin.yaml` provides the same logical
names - blueprints lift unchanged, only this file is replaced.
"""

from __future__ import annotations

import dataclasses
import importlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

from sddc.output import SddcError

_DEFAULT_BINDINGS = Path(__file__).with_name("bindings.yaml")


@dataclasses.dataclass(frozen=True)
class PluginEntry:
    """Resolved plugin entrypoint."""

    plugin: str
    op_path: str
    module: str
    attr: str

    @property
    def logical_name(self) -> str:
        return f"{self.plugin}.{self.op_path}"


class BindingError(SddcError):
    """Failure to resolve a logical implementation name."""


def load_bindings(path: Path | str | None = None) -> dict[str, Any]:
    """Load and return the raw bindings dict from disk."""
    p = Path(path) if path else _DEFAULT_BINDINGS
    if not p.exists():
        return {"plugins": {}}
    with p.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise BindingError(f"bindings file must be a mapping: {p}")
    if "plugins" not in data:
        data["plugins"] = {}
    return data


def resolve(impl: str, bindings: dict[str, Any] | None = None) -> PluginEntry:
    """Resolve a logical implementation string to a PluginEntry. The
    caller can then use `entry.module` + `entry.attr` to obtain the
    Python callable via `load_callable(entry)`.
    """
    if bindings is None:
        bindings = load_bindings()
    if "." not in impl:
        raise BindingError(f"implementation {impl!r} is not a dotted logical name")
    plugin, _, op_path = impl.partition(".")
    plugins = bindings.get("plugins") or {}
    if plugin not in plugins:
        raise BindingError(f"unknown plugin {plugin!r} in implementation {impl!r}")
    operations = plugins[plugin].get("operations") or {}
    target = operations.get(op_path)
    if target is None:
        raise BindingError(f"no operation {op_path!r} in plugin {plugin!r} (impl: {impl!r})")
    if not isinstance(target, str) or not target.startswith("python:"):
        raise BindingError(f"binding for {impl!r} must start with 'python:' (got {target!r})")
    spec = target[len("python:") :]
    if ":" in spec:
        module, attr = spec.split(":", 1)
    elif "." in spec:
        module, _, attr = spec.rpartition(".")
    else:
        raise BindingError(f"binding {target!r} for {impl!r} has no module:attr split")
    return PluginEntry(plugin=plugin, op_path=op_path, module=module, attr=attr)


def load_callable(entry: PluginEntry) -> Callable[..., Any]:
    """Import the plugin module and return the named callable."""
    try:
        mod = importlib.import_module(entry.module)
    except ImportError as e:
        raise BindingError(f"cannot import plugin module {entry.module!r}: {e}") from e
    fn = getattr(mod, entry.attr, None)
    if fn is None or not callable(fn):
        raise BindingError(f"plugin {entry.module}.{entry.attr} is not a callable")
    return fn
