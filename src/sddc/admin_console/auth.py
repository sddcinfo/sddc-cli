"""Auth for the GB10 admin console, sharing meeting-scribe's ``scribe_admin`` realm.

The console (:4443) and meeting-scribe (:443) run on the same host. Browser
cookies are host-scoped (not port-scoped), so the browser already sends a
``scribe_admin`` cookie minted on :443 to :4443 and vice versa. This module makes
the console MINT and VALIDATE that exact cookie, so one admin login works on both.

Both the cookie key and the login check come straight from meeting-scribe's
on-disk credential files (no separate console credential is trusted for the shared
realm):

  - cookie subkey: HKDF over ``admin-secret`` (master) salted with ``session-salt``,
    with ``auth-version`` mixed into the HKDF info (a factory-reset bump rotates
    every cookie), identical to ``meeting_scribe.terminal.auth.derive_cookie_subkey``
    + ``server_support.admin_auth_init``.
  - login: the candidate password is HMAC'd with ``admin-secret`` and compared to
    the persisted ``admin-password-hmac`` (the SAME check as
    ``meeting_scribe.setup_state.verify_admin_password``), so a CUSTOM admin
    password is honored and the deterministic default stops working once rotated.

The console's own ``~/.config/sddc/admin-console/secret`` is NO LONGER a credential
for the shared realm: it neither signs the cookie nor authorizes a login (that
would be a separate full-appliance-admin credential meeting-scribe's factory-reset
/ password rotation could not revoke). ``console_dir``/``load_or_create_secret`` are
kept only for the console state directory and the legacy ``password show`` CLI.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from pathlib import Path

from fastapi import HTTPException, Request

# Shared with meeting-scribe (prod cookie name, host-scoped). 7-day TTL matches
# meeting-scribe's CookieSigner so a cookie minted on :443 is not rejected here
# (and vice versa) before its real expiry.
SESSION_COOKIE = "scribe_admin"
SESSION_TTL_S = 7 * 24 * 3600

# Cookie format identifiers, byte-for-byte from meeting_scribe.terminal.auth:
# the HKDF ``info`` namespace and the per-cookie HMAC ``info`` prefix.
_COOKIE_SUBKEY_INFO = b"scribe-cookie-v36"
_COOKIE_HMAC_INFO = b"scribe-admin-cookie-v36"


# ─── shared meeting-scribe credential file resolution ────────────────


def _ms_config_dir() -> Path:
    return Path.home() / ".config" / "meeting-scribe"


def _admin_secret_path() -> Path:
    """``$SCRIBE_ADMIN_SECRET_FILE`` else ``~/.config/meeting-scribe/admin-secret``."""
    override = os.environ.get("SCRIBE_ADMIN_SECRET_FILE")
    return Path(override) if override else _ms_config_dir() / "admin-secret"


def _session_salt_path() -> Path:
    """Mirror ``admin_auth_init._session_salt_path``:
    ``$MEETING_SCRIBE_SESSION_SALT_PATH`` else ``~/.config/meeting-scribe/session-salt``."""
    override = os.environ.get("MEETING_SCRIBE_SESSION_SALT_PATH")
    return Path(override) if override else _ms_config_dir() / "session-salt"


def _ms_state_dir() -> Path:
    """Mirror ``setup_state._state_dir``: ``$SCRIBE_STATE_DIR`` else ``/var/lib/meeting-scribe``."""
    override = os.environ.get("SCRIBE_STATE_DIR", "").strip()
    return Path(override) if override else Path("/var/lib/meeting-scribe")


def _auth_version() -> int:
    """Mirror ``setup_state.auth_version``: integer ``auth-version``, default 1."""
    try:
        raw = (_ms_state_dir() / "auth-version").read_text(encoding="utf-8").strip()
    except OSError:
        return 1
    try:
        return int(raw)
    except ValueError:
        return 1


def _admin_password_hmac() -> str | None:
    try:
        return (_ms_state_dir() / "admin-password-hmac").read_text(encoding="utf-8")
    except OSError:
        return None


def _load_admin_secret() -> bytes | None:
    try:
        data = _admin_secret_path().read_bytes().strip()
    except OSError:
        return None
    return data or None


def _load_session_salt() -> bytes | None:
    try:
        data = _session_salt_path().read_bytes()
    except OSError:
        return None
    # meeting-scribe persists 32 raw bytes; require >= 16 like it does.
    return data if len(data) >= 16 else None


# ─── HKDF-SHA256 (RFC 5869), copied from meeting_scribe.terminal.auth ─────────


def _hkdf_extract(salt: bytes, ikm: bytes) -> bytes:
    return hmac.new(salt, ikm, hashlib.sha256).digest()


def _hkdf_expand(prk: bytes, info: bytes, length: int) -> bytes:
    okm = b""
    previous = b""
    counter = 1
    while len(okm) < length:
        previous = hmac.new(prk, previous + info + bytes([counter]), hashlib.sha256).digest()
        okm += previous
        counter += 1
    return okm[:length]


def _cookie_subkey() -> bytes | None:
    """Derive the shared 32-byte cookie subkey from the live on-disk inputs.

    Recomputed per call (cheap) so an ``auth-version`` bump or salt rotation takes
    effect immediately, exactly like meeting-scribe re-deriving on factory reset.
    Returns ``None`` when the master secret or salt is unreadable (fail-closed).
    """
    secret = _load_admin_secret()
    salt = _load_session_salt()
    if secret is None or salt is None:
        return None
    prk = _hkdf_extract(salt=salt, ikm=secret)
    versioned_info = _COOKIE_SUBKEY_INFO + b"|v=" + str(_auth_version()).encode()
    return _hkdf_expand(prk, info=versioned_info, length=32)


# ─── login check (shared admin-password-hmac, like setup_state) ──────────────


def verify_password(candidate: str) -> bool:
    """True iff ``candidate`` matches meeting-scribe's persisted ``admin-password-hmac``.

    Replicates ``meeting_scribe.setup_state.verify_admin_password``: HMAC the
    candidate with the shared ``admin-secret`` and constant-time compare to the
    stored value. A custom admin password is honored; the deterministic default is
    rejected once rotated. The console-local secret is NOT accepted.
    """
    cand = (candidate or "").strip()
    if not cand:
        return False
    secret = _load_admin_secret()
    stored = _admin_password_hmac()
    if secret is None or stored is None:
        return False
    expected = hmac.new(secret, cand.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(stored.strip(), expected)


# ─── signed session cookie (stateless), scheme shared with meeting-scribe ────


def _cookie_hmac(subkey: bytes, payload: bytes) -> str:
    return hmac.new(subkey, _COOKIE_HMAC_INFO + payload, hashlib.sha256).hexdigest()


def issue_cookie() -> str:
    """Mint a ``<issued>.<sid>.<hmac>`` cookie under the shared realm.

    Raises ``RuntimeError`` when the shared key is unavailable (the box is not
    provisioned). Only ever called after ``verify_password`` succeeds.
    """
    subkey = _cookie_subkey()
    if subkey is None:
        raise RuntimeError("shared admin cookie key unavailable (meeting-scribe not provisioned)")
    issued = str(int(time.time()))
    sid = secrets.token_hex(16)
    sig = _cookie_hmac(subkey, f"{issued}|{sid}".encode())
    return f"{issued}.{sid}.{sig}"


def valid_cookie(value: str | None) -> bool:
    """Fail-closed validity check for a shared ``scribe_admin`` cookie.

    Returns ``False`` for empty/malformed/old-2-part cookies, HMAC mismatch
    (wrong key or rotated auth-version), and expired/future-dated cookies.
    """
    if not value:
        return False
    parts = value.split(".")
    if len(parts) != 3:
        return False
    issued_s, sid, sig = parts
    if not issued_s or not sid or not sig:
        return False
    try:
        issued = int(issued_s)
    except ValueError:
        return False
    now = int(time.time())
    if now - issued > SESSION_TTL_S:
        return False
    if issued - now > 5:  # clock-skew tolerance, no future-dated cookies
        return False
    subkey = _cookie_subkey()
    if subkey is None:
        return False
    expected = _cookie_hmac(subkey, f"{issued_s}|{sid}".encode())
    return hmac.compare_digest(sig, expected)


def set_session_cookie(response) -> None:  # type: ignore[no-untyped-def]
    response.set_cookie(
        SESSION_COOKIE,
        issue_cookie(),
        httponly=True,
        secure=True,
        samesite="strict",
        path="/",
        max_age=SESSION_TTL_S,
    )


def clear_session_cookie(response) -> None:  # type: ignore[no-untyped-def]
    response.delete_cookie(SESSION_COOKIE, path="/")


def signed_in(request: Request) -> bool:
    return valid_cookie(request.cookies.get(SESSION_COOKIE))


def require(request: Request) -> None:
    """FastAPI gate dependency: 401 unless a valid session cookie is present."""
    if not signed_in(request):
        raise HTTPException(status_code=401, detail="admin_session_required")


# ─── console state dir + legacy console secret (NOT a shared-realm credential) ──


def console_dir() -> Path:
    """Per-appliance console state dir (override with SDDC_ADMIN_CONSOLE_DIR)."""
    base = os.environ.get("SDDC_ADMIN_CONSOLE_DIR")
    return Path(base) if base else Path.home() / ".config" / "sddc" / "admin-console"


def _secret_path() -> Path:
    return console_dir() / "secret"


def load_or_create_secret() -> str:
    """The console-local secret (32 random bytes hex).

    Kept for the console state dir + the legacy ``password show`` CLI ONLY. It no
    longer signs the shared cookie or authorizes a login (see module docstring).
    """
    path = _secret_path()
    if path.exists():
        data = path.read_text(encoding="utf-8").strip()
        if data:
            return data
    return _write_secret(path)


def rotate_secret() -> str:
    """Rotate the console-local secret. NOTE: this does NOT affect the shared
    ``scribe_admin`` cookie or login (those rotate via meeting-scribe's
    auth-version / password rotation)."""
    return _write_secret(_secret_path())


def _write_secret(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    secret = secrets.token_hex(32)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, secret.encode())
    finally:
        os.close(fd)
    os.replace(tmp, path)
    return secret


def appliance_password() -> str | None:
    """The deterministic unified password ``DellMeetingAdmin<pin>`` for DISPLAY only
    (the ``password show`` CLI). It is NOT used to authorize a login here: a rotated
    or custom admin password would make it invalid, and ``verify_password`` checks
    the live ``admin-password-hmac`` instead. ``None`` if the Service Tag is
    unreadable.
    """
    from sddc.tools.appliance_identity import recovery_admin_password

    try:
        return recovery_admin_password()
    except RuntimeError:
        return None
