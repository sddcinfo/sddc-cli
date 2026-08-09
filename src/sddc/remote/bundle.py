"""Per-box enrollment bundle: what the admin hands a support box.

The bundle carries ONLY box-scoped material, never an account API token, so a
compromised box yields just its own tunnel token. Transfer it over a secure
channel (it contains the box's SSH host private key).

  - tunnel_token : runs this box's cloudflared connector
  - admin_pubkey : the admin's SSH public key (armed into authorized_keys on enable)
  - host_key     : this box's SSH host private key (0600)
  - host_cert    : OPTIONAL host cert signed by our host CA (manual enroll path);
                   omitted for self-onboarded boxes, whose plain host key the
                   admin pins from the recorded host pubkey instead
  - hostname/ids : the Access hostname + tunnel id (provenance)
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from . import audit, paths

BUNDLE_VERSION = 1
_SECRET_KEYS = {"tunnel_token", "host_key"}


def seal_bundle(materials: dict[str, Any]) -> str:
    """Serialize the bundle to JSON. Asserts no API token leaks in."""
    forbidden = {"api_token", "CLOUDFLARE_API_TOKEN", "api_key", "CLOUDFLARE_API_KEY"}
    if forbidden & set(materials):
        raise ValueError("bundle must not contain an account API token")
    body = {"version": BUNDLE_VERSION, **materials}
    return json.dumps(body, indent=2)


def _write(path: Path, content: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(path) + ".tmp"
    with open(tmp, "w") as f:
        f.write(content)
    os.chmod(tmp, mode)
    os.replace(tmp, str(path))


def consume_bundle(bundle_json: str) -> dict[str, Any]:
    """Lay a bundle down into the durable box locations. Returns a summary.

    Write order matters for crash recovery: the idempotent material (admin
    pubkey, role, enrollment metadata, optional host cert) lands FIRST, the
    identity-locking host key and tunnel token LAST. A crash mid-layout then
    leaves a half state the next bootstrap heals through the Worker's
    signed-recovery path instead of a fresh-registration 409.
    """
    data = json.loads(bundle_json)
    if data.get("version") != BUNDLE_VERSION:
        raise ValueError(f"unsupported bundle version: {data.get('version')}")
    paths.ensure_dirs()
    _write(paths.ADMIN_PUBKEY, data["admin_pubkey"].strip() + "\n", 0o644)
    host_cert = (data.get("host_cert") or "").strip()
    if host_cert:
        _write(paths.HOST_CERT, host_cert + "\n", 0o644)
    _write(paths.ROLE_FILE, "support\n", 0o644)
    meta = {k: data.get(k) for k in ("hostname", "tunnel_id")}
    _write(paths.ENROLL_META, json.dumps(meta, indent=2) + "\n", 0o644)
    _write(paths.HOST_KEY, data["host_key"].rstrip("\n") + "\n", 0o600)
    _write(paths.TUNNEL_TOKEN_FILE, data["tunnel_token"].strip() + "\n", 0o600)
    return {"hostname": data.get("hostname"), "installed": True}


# Mode bits a secret-bearing file must never carry: group/other write, other read.
_LOOSE_SECRET_BITS = 0o026


def guard_secret_perms(path: Path) -> bool:
    """Tighten a secret file (tunnel token / host key / admin key) to 0o600.

    Returns True when a loose mode was found and fixed. The warning goes to
    the audit log when writable, else stderr; never raises (a perms guard must
    not break the read it protects).
    """
    try:
        mode = os.stat(path).st_mode & 0o777
    except OSError:
        return False
    if not (mode & _LOOSE_SECRET_BITS):
        return False
    try:
        os.chmod(path, 0o600)
    except OSError:
        return False
    msg = f"tightened {path} from {oct(mode)} to 0o600"
    if not audit.record("perms-fix", msg):
        print(f"sddc-remote: {msg}", file=sys.stderr)
    return True


def read_secret(path: Path) -> str:
    """Read a secret-bearing file, healing loose permissions first."""
    guard_secret_perms(path)
    return path.read_text()
