"""Admin-device side: singleton serial posture, device registry, connect.

The admin box is the single authorized device. `init` records exactly one Dell
service tag in the Cloudflare serial-number posture allow-list and is
fail-closed: running it on a different box refuses (no silent widening); only
`rotate` may replace the recorded device. `connect` opens an SSH session via
`cloudflared access ssh` (connect service token, no human login), with strict
host-key checking: a retained host-CA `@cert-authority` line covers manually
enrolled (CA-signed) boxes; self-onboarded boxes are pinned by the host key
recorded at onboard (trust-on-first-use, then fail closed on change; `rekey`
re-pins after operator review).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import enroll

ADMIN_DIR = enroll.HOST_CA_DIR
ADMIN_SERIAL_FILE = ADMIN_DIR / "admin-serial"
KNOWN_HOSTS = ADMIN_DIR / "known_hosts"
PINNED_HOSTS = ADMIN_DIR / "pinned_hosts.json"  # tag -> trusted SSH host pubkey
POSTURE_NAME = "sddc-admin-device"
SERIAL_POSTURE_LIST = "sddc-admin-serial"  # WARP device-posture record (singleton)
# The admin SSH keypair: private stays here, public goes into each box's bundle.
ADMIN_SSH_KEY = ADMIN_DIR / "id_ed25519"
ADMIN_SSH_PUB = ADMIN_DIR / "id_ed25519.pub"


def ensure_admin_key(run=enroll._run) -> str:
    """Create the admin SSH keypair if absent. Returns the public key text."""
    ADMIN_DIR.mkdir(parents=True, exist_ok=True)
    if not ADMIN_SSH_KEY.exists():
        run(["ssh-keygen", "-t", "ed25519", "-f", str(ADMIN_SSH_KEY), "-N", "", "-C", "sddc-remote-admin"])
    return ADMIN_SSH_PUB.read_text().strip()


class SingletonViolation(Exception):
    """Raised when init runs on a device other than the recorded admin."""


def _this_service_tag() -> str:
    from sddc.tools.appliance_identity import service_tag_or_raise

    return service_tag_or_raise()


def _recorded_serial() -> str | None:
    try:
        return ADMIN_SERIAL_FILE.read_text().strip() or None
    except FileNotFoundError:
        return None


def _record_serial(serial: str) -> None:
    ADMIN_DIR.mkdir(parents=True, exist_ok=True)
    ADMIN_SERIAL_FILE.write_text(serial + "\n")


def ensure_serial_singleton(mgr: Any, serial: str, *, allow_replace: bool) -> str:
    """Maintain the serial allow-list at EXACTLY one entry. Returns posture id.

    Fail-closed: if a different serial is already recorded and not allow_replace,
    refuse. Reconciles the Cloudflare list + posture rule to the single serial.
    """
    prior = _recorded_serial()
    if prior and prior != serial and not allow_replace:
        raise SingletonViolation(
            f"admin device already recorded as serial {prior!r}; this box is {serial!r}. "
            "Use `sddc remote admin rotate` to replace it (revokes the prior device)."
        )

    lst = mgr.get_serial_list(SERIAL_POSTURE_LIST)
    if lst is None:
        lst = mgr.create_serial_list(SERIAL_POSTURE_LIST, [serial])
    else:
        mgr.set_serial_list_items(lst["id"], [serial])  # singleton: exactly one
    list_id = lst["id"]

    posture_id = _ensure_posture_rule(mgr, list_id)
    _record_serial(serial)
    return posture_id


def _ensure_posture_rule(mgr: Any, list_id: str) -> str:
    """Create (or find) the serial_number device-posture rule referencing list."""
    acct = mgr.account_id
    rules = mgr._api("GET", f"/accounts/{acct}/devices/posture") or []
    for r in rules:
        if r.get("name") == POSTURE_NAME:
            return r.get("id", "")
    body = {
        "name": POSTURE_NAME,
        "type": "serial_number",
        "input": {"id": list_id},
        "match": [{"platform": "linux"}],
    }
    created = mgr._api("POST", f"/accounts/{acct}/devices/posture", body)
    return created.get("id", "") if isinstance(created, dict) else ""


def init(mgr: Any, *, allow_replace: bool = False, run=enroll._run) -> dict[str, Any]:
    """Set this box up as the admin device (host CA + singleton serial posture)."""
    serial = _this_service_tag()
    enroll.ensure_host_ca(run)
    ensure_admin_key(run)  # the admin SSH keypair (pubkey goes to each box)
    posture_id = ensure_serial_singleton(mgr, serial, allow_replace=allow_replace)
    ADMIN_DIR.mkdir(parents=True, exist_ok=True)
    (ADMIN_DIR / "role").write_text("admin\n")
    # Now that this box is the admin, hand the :4443 console the Cloudflare creds
    # it needs to list enrolled devices (so the first setup leaves it working).
    # Best-effort: a cred hiccup must not fail admin init.
    try:
        from sddc.admin_console import cf_env

        cf_env.reconcile(restart=True)
    except Exception:
        pass
    return {"role": "admin", "serial": serial, "posture_id": posture_id}


def rotate(mgr: Any, *, run=enroll._run) -> dict[str, Any]:
    """Replace the recorded admin device with this one, revoking the prior."""
    prior = _recorded_serial()
    result = init(mgr, allow_replace=True, run=run)
    result["rotated_from"] = prior
    # best-effort: revoke the prior device's Zero Trust registration
    if prior:
        try:
            _revoke_devices_by_serial(mgr, prior)
            result["prior_revoked"] = True
        except Exception:
            result["prior_revoked"] = False
    return result


def _revoke_devices_by_serial(mgr: Any, serial: str) -> None:
    acct = mgr.account_id
    devices = mgr._api("GET", f"/accounts/{acct}/devices") or []
    for d in devices:
        if d.get("serial_number") == serial and d.get("id"):
            mgr._api("POST", f"/accounts/{acct}/devices/{d['id']}/revoke")


def list_boxes(mgr: Any) -> list[dict[str, Any]]:
    """Enrolled support boxes + whether each is currently calling in.

    ``pinned`` is read from the local pin store (cheap, no DNS); the host key is
    actually fetched + pinned at connect time, not on every list refresh.
    """
    pins = _load_pins()
    out = []
    for t in mgr.list_tunnels():
        if not t.name.startswith("sddc-support-"):
            continue
        tag = t.name[len("sddc-support-") :]
        out.append(
            {
                "tag": tag,
                "hostname": enroll.target_hostname(tag),
                "tunnel_id": t.id,
                "calling_in": t.conns_active > 0,
                "status": t.status,
                "pinned": tag in pins,
            }
        )
    return out


class HostKeyMismatch(Exception):
    """The box's recorded host key differs from the pinned one (fail closed)."""


def _load_pins() -> dict[str, str]:
    try:
        data = json.loads(PINNED_HOSTS.read_text())
        return data if isinstance(data, dict) else {}
    except FileNotFoundError, json.JSONDecodeError:
        return {}


def _save_pins(pins: dict[str, str]) -> None:
    ADMIN_DIR.mkdir(parents=True, exist_ok=True)
    PINNED_HOSTS.write_text(json.dumps(pins, indent=2) + "\n")


def _parse_txt_pubkey(content: str) -> str | None:
    """The onboarding Worker stores the host pubkey JSON-encoded in a TXT."""
    content = (content or "").strip()
    try:
        val = json.loads(content)
        if isinstance(val, str):
            content = val
    except json.JSONDecodeError:
        content = content.strip('"')
    return content.strip() or None


def read_host_pubkey(tag: str, dns_read=None) -> str | None:
    """Read the box's recorded SSH host pubkey from its `_sddc-host.<host>` TXT.

    ``dns_read(name)`` is injected in tests; by default the legacy zone client
    reads the record over the CF API (the TXT is not resolved publicly).
    """
    name = f"_sddc-host.{enroll.target_hostname(tag)}"
    if dns_read is not None:
        return _parse_txt_pubkey(dns_read(name) or "")
    from sddc.cloudflare import get_cloudflare_client

    recs = get_cloudflare_client().list_dns_records(name=name) or []
    if not recs:
        return None
    rec = recs[0]
    content = rec.get("content") if isinstance(rec, dict) else getattr(rec, "content", None)
    return _parse_txt_pubkey(content or "")


def pin_host_key(tag: str, *, rekey: bool = False, dns_read=None) -> dict[str, Any]:
    """Pin the box's SSH host key. Trust-on-first-use the recorded key, then fail
    closed if a later record differs (unless ``rekey``). Returns a summary."""
    current = read_host_pubkey(tag, dns_read=dns_read)
    if not current:
        return {"tag": tag, "host_pubkey": None, "action": "no_record"}
    pins = _load_pins()
    stored = pins.get(tag)
    if stored and stored != current and not rekey:
        raise HostKeyMismatch(
            f"SSH host key for {tag} differs from the pinned one. If this box was "
            f"rebuilt or rotated, run `sddc remote admin rekey {tag}` to re-pin."
        )
    action = "rekeyed" if (stored and stored != current) else ("unchanged" if stored else "pinned")
    pins[tag] = current
    _save_pins(pins)
    return {"tag": tag, "host_pubkey": current, "action": action}


def write_known_hosts(host_ca_pub: str | None = None) -> Path:
    """Managed known_hosts: the host-CA line (fallback for manually-enrolled,
    CA-signed boxes) PLUS a pinned `<hostname> <pubkey>` line per onboarded box."""
    ADMIN_DIR.mkdir(parents=True, exist_ok=True)
    if host_ca_pub is None and enroll.HOST_CA_PUB.exists():
        host_ca_pub = enroll.HOST_CA_PUB.read_text()
    lines: list[str] = []
    if host_ca_pub:
        lines.append(f"@cert-authority *{enroll.RS_SUFFIX} {host_ca_pub.strip()}")
    for tag, pubkey in _load_pins().items():
        lines.append(f"{enroll.target_hostname(tag)} {pubkey.strip()}")
    KNOWN_HOSTS.write_text("\n".join(lines) + "\n")
    return KNOWN_HOSTS


def connect_argv(tag: str) -> list[str]:
    """SSH argv to a box via `cloudflared access ssh` (headless, no WARP).

    The ProxyCommand authenticates to the box's self-hosted Access app with the
    connect service token (env, see connect_env) and gets a short-lived cert from
    the Cloudflare SSH CA. Strict host-key checking via our host CA (no TOFU). No
    PIN on argv: the gate prompts for it over the channel.
    """
    hostname = enroll.target_hostname(tag)
    proxy = f"cloudflared access ssh --hostname {hostname}"
    return [
        "ssh",
        "-i",
        str(ADMIN_SSH_KEY),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        f"ProxyCommand={proxy}",
        "-o",
        f"UserKnownHostsFile={KNOWN_HOSTS}",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPath={ADMIN_DIR}/cm-%r@%h:%p",
        "-o",
        "ControlPersist=300",
        f"{enroll.SUPPORT_USER}@{hostname}",
    ]


def exec_argv(tag: str) -> list[str]:
    """SSH argv for a NON-interactive driven session (scriptable management).

    Same edge + strict-host-key path as ``connect_argv`` but with no PTY and no
    connection multiplexing: each exec is a clean, stateless channel. The remote
    command is passed as the final argv element so the box-side gate receives it
    as ``SSH_ORIGINAL_COMMAND`` and runs it after the PIN (fed on stdin) checks
    out. The caller appends the command; the PIN never touches argv.
    """
    hostname = enroll.target_hostname(tag)
    proxy = f"cloudflared access ssh --hostname {hostname}"
    return [
        "ssh",
        "-T",  # no PTY: this is a piped, non-interactive run
        "-i",
        str(ADMIN_SSH_KEY),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",  # never fall back to an interactive prompt
        "-o",
        f"ProxyCommand={proxy}",
        "-o",
        f"UserKnownHostsFile={KNOWN_HOSTS}",
        "-o",
        "StrictHostKeyChecking=yes",
        f"{enroll.SUPPORT_USER}@{hostname}",
    ]


def connect_env() -> dict[str, str]:
    """Env for `cloudflared access ssh`: the connect service token (no human login)."""
    import os

    from sddc import creds

    env = os.environ.copy()
    cid = creds.get_credential("CF_ACCESS_CLIENT_ID")
    csec = creds.get_credential("CF_ACCESS_CLIENT_SECRET")
    if cid and csec:
        env["CF_ACCESS_CLIENT_ID"] = cid
        env["CF_ACCESS_CLIENT_SECRET"] = csec
        # `cloudflared access ssh` reads the service token from THESE env names
        # (TUNNEL_SERVICE_TOKEN_*), not CF_ACCESS_* (which are the HTTP-header
        # names). Without them cloudflared falls back to interactive browser
        # auth and the WebSocket upgrade fails ("websocket: bad handshake").
        env["TUNNEL_SERVICE_TOKEN_ID"] = cid
        env["TUNNEL_SERVICE_TOKEN_SECRET"] = csec
    return env


def admin_meta() -> dict[str, Any]:
    return {
        "role": (ADMIN_DIR / "role").read_text().strip() if (ADMIN_DIR / "role").exists() else None,
        "serial": _recorded_serial(),
        "known_hosts": str(KNOWN_HOSTS),
    }


def _dump(obj: Any) -> str:
    return json.dumps(obj, indent=2)
