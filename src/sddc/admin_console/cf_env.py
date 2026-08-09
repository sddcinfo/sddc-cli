"""Cloudflare credentials for the admin console (device-management listing).

The console lists enrolled support boxes by querying Cloudflare (`remote/admin.py:
list_boxes`), which needs Cloudflare creds in the process environment. The
`sddc-gb10-admin.service` unit only carries HOME+PATH, so without this the query
throws and the Remote card shows a blank "no devices" forever.

`reconcile()` materializes the creds the admin box ALREADY holds into a 0600
EnvironmentFile the unit loads (`EnvironmentFile=-`). It is gated on the local
admin role marker: only the designated admin box gets the file, so the admin
token is never dropped onto a customer appliance. On a non-admin box (or when a
complete credential tuple cannot be resolved) it removes any stale file.

Called from `sddc gb10 admin install` (already-admin box) and from
`sddc remote admin init` right after that command writes the admin role marker
(so a fresh control box's first setup leaves the console able to list).
"""

from __future__ import annotations

import os
from pathlib import Path

from sddc.tools import systemd_user

_ADMIN_UNIT = "sddc-gb10-admin.service"

# A complete Cloudflare credential tuple, either form. AccessManager needs the
# account id in BOTH cases (it builds account-scoped URLs).
_TUPLE_TOKEN = ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID")
_TUPLE_KEY = ("CLOUDFLARE_API_KEY", "CLOUDFLARE_EMAIL", "CLOUDFLARE_ACCOUNT_ID")


def env_file() -> Path:
    return Path.home() / ".config" / "sddc" / "admin-console" / "cloudflare.env"


def _role() -> str | None:
    """The local remote-support role marker ('admin'/'support'), or None."""
    from sddc.remote import admin as _admin
    from sddc.remote import paths as _paths

    for f in (_admin.ADMIN_DIR / "role", _paths.ROLE_FILE):
        try:
            role = f.read_text().strip()
        except OSError:
            continue
        if role:
            return role
    return None


def _resolve_creds() -> dict[str, str]:
    """Cloudflare vars from the environment, falling back to the age store."""
    wanted = set(_TUPLE_TOKEN) | set(_TUPLE_KEY)
    found = {k: os.environ[k] for k in wanted if os.environ.get(k)}
    if _complete(found):
        return found
    # Fall back to the encrypted store (admin box holds these); best-effort.
    try:
        from sddc import creds as _creds

        store = _creds.decrypt_credentials(_creds.state_root())
    except Exception:
        store = {}
    for k in wanted:
        if k not in found and store.get(k):
            found[k] = store[k]
    return found


def _complete(d: dict[str, str]) -> tuple[str, ...] | None:
    """Return the complete tuple present in ``d``, or None."""
    if all(d.get(k) for k in _TUPLE_TOKEN):
        return _TUPLE_TOKEN
    if all(d.get(k) for k in _TUPLE_KEY):
        return _TUPLE_KEY
    return None


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def reconcile(*, restart: bool = True) -> dict:
    """Write/refresh or remove the console CF env-file for THIS box.

    Returns a small status dict (written/reason) for the caller to report. Never
    raises on a benign condition (not admin / no creds) - those are normal.
    """
    path = env_file()
    role = _role()
    if role != "admin":
        _remove(path)
        return {"written": False, "reason": "not_admin", "role": role}

    creds = _resolve_creds()
    tuple_keys = _complete(creds)
    if tuple_keys is None:
        _remove(path)
        return {"written": False, "reason": "incomplete_creds"}

    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(f"{k}={creds[k]}\n" for k in tuple_keys)
    # Write 0600 atomically.
    tmp = path.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(body)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)

    restarted = False
    if restart and systemd_user.is_active(_ADMIN_UNIT):
        # try-restart: restart only if running, so this never STARTS a unit the
        # caller meant to leave stopped (e.g. `admin install --no-start`).
        systemd_user.systemctl("try-restart", _ADMIN_UNIT)
        restarted = True
    return {"written": True, "auth": tuple_keys[0], "restarted": restarted, "path": str(path)}
