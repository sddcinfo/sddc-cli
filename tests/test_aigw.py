"""Guard tests for the ``sddc aigw`` AI gateway.

The gateway MUST stay keyless: it fronts a keyless vLLM engine and has to be a
drop-in for existing connectors and dashboard health probes (an unauthenticated
``GET /v1/models`` must return 200, not 401). These static checks fail CI if any
future change reintroduces authentication into the manifests or the command code.
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from sddc.commands.aigw import _core

# Tokens that would signal authentication creeping back into the gateway.
_AUTH_MARKERS = ("master_key", "LITELLM_MASTER_KEY", "virtual_key", "Authorization")


def _data(name: str) -> str:
    return (_core.data_dir() / name).read_text()


def test_config_has_no_auth() -> None:
    """The parsed config must not configure a master key (keyless gateway).

    Parse the YAML so explanatory comments mentioning ``master_key`` do not
    trip the check; only real config keys count.
    """
    cfg = yaml.safe_load(_data("config.yaml"))
    assert "general_settings" not in cfg, "general_settings is where auth lives; keep it out"
    assert "master_key" not in json.dumps(cfg), "gateway config reintroduced a master key; keep it keyless"


def test_deploy_injects_no_master_key() -> None:
    """deploy.yaml must not inject a LITELLM_MASTER_KEY env into the pod."""
    assert "LITELLM_MASTER_KEY" not in _data("deploy.yaml"), (
        "deploy.yaml reintroduced LITELLM_MASTER_KEY; the gateway must stay keyless"
    )


def test_command_code_mints_no_key() -> None:
    """The aigw command code must not generate or wire any auth key."""
    pkg = Path(_core.__file__).parent
    for src in pkg.glob("*.py"):
        text = src.read_text()
        for marker in _AUTH_MARKERS:
            assert marker not in text, f"{src.name} contains '{marker}'; the AI gateway must stay keyless"
