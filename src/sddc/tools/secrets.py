"""Secret storage helpers for sddc-cli.

Stores secrets in ~/.config/sddc-cli/secrets.json with 0600 file permissions.
The require_secret() interface is storage-agnostic -- callers never see the
storage layer, so a future version can swap to keyring/age/SOPS without
changing any command code.
"""

import json
import os
from pathlib import Path

import click

SECRETS_DIR = Path("~/.config/sddc-cli").expanduser()
SECRETS_FILE = SECRETS_DIR / "secrets.json"


def _ensure_dir():
    """Create secrets directory if it doesn't exist."""
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SECRETS_DIR, 0o700)


def load_secrets() -> dict:
    """Load secrets from file. Returns empty dict if file missing."""
    if not SECRETS_FILE.exists():
        return {}
    with open(SECRETS_FILE) as f:
        return json.load(f)


def save_secrets(data: dict):
    """Save secrets to file with 0600 permissions."""
    _ensure_dir()
    with open(SECRETS_FILE, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.chmod(SECRETS_FILE, 0o600)


def get_secret(namespace: str, key: str, default=None) -> str:
    """Get a single secret value. Returns default if missing."""
    data = load_secrets()
    return data.get(namespace, {}).get(key, default)


def require_secret(namespace: str, key: str) -> str:
    """Get a secret value, raising ClickException if missing."""
    value = get_secret(namespace, key)
    if value is None:
        raise click.ClickException(f"Missing secret {namespace}/{key}. Run: sddc secrets set {namespace}/{key}")
    return value
