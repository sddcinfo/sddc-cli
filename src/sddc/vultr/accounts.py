"""Which Vultr account an operation targets, and where its key is kept.

More than one account is not hypothetical: the Japanese egress node lives in a
personal account while everything else the estate touches does not. Naming the
account in config rather than in code means adding another one is an entry and
an encrypted key, with nothing to deploy.

Keys live in the age store like every other credential here. They are read
through `creds.get_credential`, never printed, and never written to a file that
is not encrypted.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from ..creds import get_credential, state_root

DEFAULT_CONFIG = "provisioning/vultr/accounts.yaml"


class VultrAccountError(RuntimeError):
    """No usable credential for the requested account."""


def _config_path(root: Path | None = None) -> Path:
    base = root or state_root()
    return base / DEFAULT_CONFIG


def _load(root: Path | None = None) -> dict[str, Any]:
    path = _config_path(root)
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def list_accounts(root: Path | None = None) -> dict[str, str]:
    """Account name to the credential key holding its API key."""
    data = _load(root)
    accounts = data.get("accounts") or {}
    return {str(name): str(key) for name, key in accounts.items()}


def default_account(root: Path | None = None) -> str:
    data = _load(root)
    named = data.get("default")
    if named:
        return str(named)
    accounts = list_accounts(root)
    if len(accounts) == 1:
        return next(iter(accounts))
    raise VultrAccountError(f"no default Vultr account configured; pass --account or set `default` in {DEFAULT_CONFIG}")


def resolve_api_key(account: str | None = None, root: Path | None = None) -> tuple[str, str]:
    """Return (account name, API key).

    The environment wins for the default account only, so an operator can
    export a key for a one-off without that key silently applying to whichever
    account the next command names.
    """
    name = account or default_account(root)
    accounts = list_accounts(root)
    if name not in accounts:
        known = ", ".join(sorted(accounts)) or "none configured"
        raise VultrAccountError(f"unknown Vultr account {name!r} (known: {known})")

    if account is None or account == default_account(root):
        from_env = os.environ.get("VULTR_API_KEY")
        if from_env:
            return name, from_env

    key_name = accounts[name]
    value = get_credential(key_name, root)
    if not value:
        raise VultrAccountError(f"Vultr account {name!r} needs credential {key_name!r}; set it with `sddc creds set`")
    return name, value
