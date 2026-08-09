"""Tests for the GB10 admin console auth, sharing meeting-scribe's scribe_admin realm.

The console mints/validates the SAME cookie as meeting-scribe and authorizes against
the SAME admin-password-hmac, all derived from meeting-scribe's on-disk credential
files (resolved via env overrides here). The console-local secret is NOT a credential
for the shared realm.
"""

from __future__ import annotations

import hashlib
import hmac
from types import SimpleNamespace

import pytest

from sddc.admin_console import auth


def _hmac_pw(secret: bytes, pw: str) -> str:
    return hmac.new(secret, pw.encode("utf-8"), hashlib.sha256).hexdigest()


@pytest.fixture(autouse=True)
def realm(monkeypatch, tmp_path):
    """Point the console at a tmp meeting-scribe credential set via the exact env
    overrides meeting-scribe honors, and seed the four files."""
    cfg = tmp_path / "ms-config"
    state = tmp_path / "ms-state"
    cfg.mkdir()
    state.mkdir()
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))

    secret_path = cfg / "admin-secret"
    secret_path.write_text("a" * 64, encoding="utf-8")  # 32-byte hex, like the real file
    salt_path = cfg / "session-salt"
    salt_path.write_bytes(b"S" * 32)

    monkeypatch.setenv("SCRIBE_ADMIN_SECRET_FILE", str(secret_path))
    monkeypatch.setenv("MEETING_SCRIBE_SESSION_SALT_PATH", str(salt_path))
    monkeypatch.setenv("SCRIBE_STATE_DIR", str(state))

    (state / "auth-version").write_text("1", encoding="utf-8")
    password = "DellMeetingAdmin9416"
    secret_bytes = secret_path.read_bytes().strip()
    (state / "admin-password-hmac").write_text(_hmac_pw(secret_bytes, password), encoding="utf-8")

    return SimpleNamespace(
        cfg=cfg,
        state=state,
        secret_path=secret_path,
        salt_path=salt_path,
        secret_bytes=secret_bytes,
        password=password,
    )


# ── login: shared admin-password-hmac ────────────────────────────────


def test_verify_password_uses_shared_hmac(realm):
    assert auth.verify_password(realm.password) is True
    assert auth.verify_password(realm.password + "x") is False
    assert auth.verify_password("") is False


def test_custom_password_overrides_default(realm):
    # A custom admin password rewrites the hmac: custom accepted, default rejected.
    custom = "hunter2-custom"
    (realm.state / "admin-password-hmac").write_text(_hmac_pw(realm.secret_bytes, custom), encoding="utf-8")
    assert auth.verify_password(custom) is True
    assert auth.verify_password(realm.password) is False  # the DellMeetingAdmin<pin> default
    # ... and only the accepted credential can mint a cookie that validates.
    assert auth.verify_password(custom) and auth.valid_cookie(auth.issue_cookie())


def test_console_local_secret_cannot_authenticate(realm):
    # The console's own secret must NOT be a shared-realm credential.
    console_secret = auth.load_or_create_secret()
    assert auth.verify_password(console_secret) is False


def test_verify_password_false_when_hmac_missing(realm):
    (realm.state / "admin-password-hmac").unlink()
    assert auth.verify_password(realm.password) is False


# ── cookie: shared scheme ────────────────────────────────────────────


def test_cookie_roundtrip(realm):
    cookie = auth.issue_cookie()
    assert cookie.count(".") == 2  # issued.sid.hmac (3-part)
    assert auth.valid_cookie(cookie) is True
    assert auth.valid_cookie(None) is False
    assert auth.valid_cookie("garbage") is False
    assert auth.valid_cookie("123.deadbeef") is False  # old 2-part format rejected
    assert auth.valid_cookie("123.sid.bad") is False  # bad signature


def test_cookie_expires(realm, monkeypatch):
    import time as _t

    now = _t.time()
    cookie = auth.issue_cookie()
    assert auth.valid_cookie(cookie) is True
    monkeypatch.setattr(auth.time, "time", lambda: now + auth.SESSION_TTL_S + 10)
    assert auth.valid_cookie(cookie) is False


def test_cookie_future_dated_rejected(realm, monkeypatch):
    import time as _t

    now = _t.time()
    cookie = auth.issue_cookie()
    assert auth.valid_cookie(cookie) is True
    # Issue a cookie 100s in the future; it must be rejected (clock-skew guard).
    monkeypatch.setattr(auth.time, "time", lambda: now + 100)
    future_cookie = auth.issue_cookie()
    monkeypatch.setattr(auth.time, "time", lambda: now)
    assert auth.valid_cookie(future_cookie) is False


def test_auth_version_bump_invalidates_cookie(realm):
    cookie = auth.issue_cookie()
    assert auth.valid_cookie(cookie) is True
    (realm.state / "auth-version").write_text("2", encoding="utf-8")  # factory-reset bump
    assert auth.valid_cookie(cookie) is False


def test_salt_override_is_used_by_mint_and_verify(realm, monkeypatch):
    cookie = auth.issue_cookie()
    assert auth.valid_cookie(cookie) is True
    # Repoint the salt override at different bytes: the old cookie no longer
    # validates (verify honored the override) and fresh cookies use the new salt.
    other_salt = realm.cfg / "session-salt-2"
    other_salt.write_bytes(b"T" * 32)
    monkeypatch.setenv("MEETING_SCRIBE_SESSION_SALT_PATH", str(other_salt))
    assert auth.valid_cookie(cookie) is False
    assert auth.valid_cookie(auth.issue_cookie()) is True


def test_missing_shared_key_fails_closed(realm):
    realm.secret_path.unlink()
    assert auth.valid_cookie("1.sid.sig") is False
    with pytest.raises(RuntimeError):
        auth.issue_cookie()


def test_rotate_console_secret_does_not_touch_shared_cookie(realm):
    cookie = auth.issue_cookie()
    auth.rotate_secret()  # rotates the console-local secret only
    assert auth.valid_cookie(cookie) is True  # shared cookie unaffected


# ── cross-compatibility with meeting-scribe's own signer (when importable) ──


def test_independent_scheme_vector(realm):
    # Reproduce the meeting-scribe scheme with raw hmac/hashlib (no auth.py internals)
    # and assert auth.valid_cookie accepts the result. Always runs (unlike the
    # cross-import test), so it guards against any drift in the HKDF/HMAC bytes.
    import time as _t

    prk = hmac.new(realm.salt_path.read_bytes(), realm.secret_bytes, hashlib.sha256).digest()
    info = b"scribe-cookie-v36" + b"|v=1"
    subkey = hmac.new(prk, info + bytes([1]), hashlib.sha256).digest()  # HKDF-Expand, 1 block
    issued = str(int(_t.time()))
    sid = "feedface"
    good = hmac.new(subkey, b"scribe-admin-cookie-v36" + f"{issued}|{sid}".encode(), hashlib.sha256).hexdigest()
    assert auth.valid_cookie(f"{issued}.{sid}.{good}") is True
    # A cookie signed under a DIFFERENT hmac info (e.g. the kiosk namespace) is rejected.
    bad = hmac.new(subkey, b"scribe-kiosk-cookie-v1" + f"{issued}|{sid}".encode(), hashlib.sha256).hexdigest()
    assert auth.valid_cookie(f"{issued}.{sid}.{bad}") is False


def test_cross_validates_meeting_scribe_cookie(realm):
    ms_auth = pytest.importorskip("meeting_scribe.terminal.auth")
    subkey = ms_auth.derive_cookie_subkey(realm.secret_bytes, realm.salt_path.read_bytes(), 1)
    signer = ms_auth.CookieSigner(secret=subkey)
    ms_cookie = signer.issue()
    # A cookie minted by meeting-scribe validates here, and ours validates there.
    assert auth.valid_cookie(ms_cookie) is True
    assert signer.verify(auth.issue_cookie()) is True


# ── gate dependency ──────────────────────────────────────────────────


class _FakeReq:
    def __init__(self, cookies=None):
        self.cookies = cookies or {}


def test_signed_in_and_require(realm):
    from fastapi import HTTPException

    cookie = auth.issue_cookie()
    assert auth.signed_in(_FakeReq({auth.SESSION_COOKIE: cookie})) is True
    assert auth.signed_in(_FakeReq({})) is False
    auth.require(_FakeReq({auth.SESSION_COOKIE: cookie}))  # no raise
    with pytest.raises(HTTPException) as exc:
        auth.require(_FakeReq({}))
    assert exc.value.status_code == 401


def test_appliance_password_none_when_tag_unreadable(monkeypatch):
    from sddc.tools import appliance_identity

    monkeypatch.setattr(appliance_identity, "detect_service_tag", lambda: "")
    assert auth.appliance_password() is None
