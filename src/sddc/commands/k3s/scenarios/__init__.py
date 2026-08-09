"""k3s demo scenarios - injectable bugs for autosre troubleshooting demos.

Each scenario is a dict with:
  - symptoms: human-readable description of what the operator sees
  - playbook: step-by-step diagnostic and recovery guide
  - inject: callable that applies the bug via kubectl
  - cleanup: callable that removes the bug

All scenarios are implemented as k8s primitives (ConfigMap patches,
env var injection, NetworkPolicy, etc.).

Registration pattern: each category module calls register_fn(name, info_dict)
where info_dict has symptoms + playbook. The inject/cleanup functions are
resolved by convention: register_fn("asr-oom", {...}) → inject_asr_oom,
cleanup_asr_oom from the same module.
"""

from __future__ import annotations

from sddc.commands.k3s.scenarios import (  # side-effect: register in _registry
    broken_cluster,
    broken_config,
    broken_network,
    broken_process,
)

# Registry of all scenarios, keyed by name.
_registry: dict[str, dict] = {}


def _register(name: str, info: dict) -> None:
    _registry[name] = info


def _register_all() -> None:
    """Register all scenario modules, resolving inject/cleanup by convention."""
    _do_register_all(broken_process)
    _do_register_all(broken_network)
    _do_register_all(broken_config)
    _do_register_all(broken_cluster)


def _do_register_all(module) -> None:
    """Register scenarios from a module, resolving inject/cleanup functions."""
    # Find all top-level dicts that look like scenario definitions.
    # Each module defines module-level dicts like _asr_oom = {...}
    # and functions like inject_asr_oom, cleanup_asr_oom.
    for attr_name in dir(module):
        if not attr_name.startswith("_"):
            continue
        scenario_name = attr_name.lstrip("_")
        if not scenario_name or scenario_name[0].isdigit():
            continue
        info = getattr(module, attr_name)
        if not isinstance(info, dict):
            continue
        if "symptoms" not in info:
            continue

        # Resolve inject/cleanup by convention: inject_<name>, cleanup_<name>.
        inject_fn = getattr(module, f"inject_{scenario_name}", None)
        cleanup_fn = getattr(module, f"cleanup_{scenario_name}", None)

        entry = dict(info)  # shallow copy
        if callable(inject_fn):
            entry["inject"] = inject_fn
        if callable(cleanup_fn):
            entry["cleanup"] = cleanup_fn

        _registry[scenario_name] = entry


_register_all()

ALL_SCENARIOS: dict[str, dict] = dict(sorted(_registry.items()))
