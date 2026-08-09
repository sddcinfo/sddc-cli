"""Tests for the remote-support engine: enroll, admin singleton, bundle, install."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from sddc.remote import admin, bundle, connector, enroll, paths


class FakeTunnel:
    def __init__(self, id, name, conns=0, status="healthy"):
        self.id = id
        self.name = name
        self.conns_active = conns
        self.status = status


class FakeMgr:
    """Minimal AccessManager stand-in for enroll/admin orchestration."""

    account_id = "acct123"

    def __init__(self):
        self.tunnels: dict[str, FakeTunnel] = {}
        self.apps: dict[str, Any] = {}
        self.policies: list = []
        self.service_tokens: dict[str, Any] = {}
        self.serial_lists: dict[str, dict] = {}
        self.posture_rules: list = []
        self.ingress = None
        self._api_calls: list = []

    # tunnels
    def get_tunnel_by_name(self, name):
        return self.tunnels.get(name)

    def create_tunnel(self, name):
        t = FakeTunnel(f"tid-{name}", name)
        self.tunnels[name] = t
        return t

    def get_tunnel_token(self, tid):
        return f"TOKEN-{tid}"

    def set_tunnel_ingress(self, tid, ingress):
        self.ingress = ingress
        return {}

    def list_tunnels(self, include_deleted=False):
        return list(self.tunnels.values())

    # service tokens
    def get_service_token_by_name(self, name):
        return self.service_tokens.get(name)

    def create_service_token(self, name, duration="8760h"):
        from sddc.cloudflare.models import ServiceToken

        tok = ServiceToken(id=f"tid-{name}", name=name, client_id=f"{name}.access", client_secret="sec")
        self.service_tokens[name] = tok
        return tok

    # self-hosted apps
    def get_application_by_domain(self, domain):
        return self.apps.get(domain)

    def create_application(self, name, domain, app_type="self_hosted", session_duration="1h"):
        from sddc.cloudflare.models import AccessApplication

        app = AccessApplication(id=f"app-{name}", name=name, domain=domain, type=app_type)
        self.apps[domain] = app
        return app

    def create_service_token_policy(self, app_id, name, token_ids, precedence=1):
        self.policies.append({"app_id": app_id, "tokens": token_ids})
        return {"id": "pol-1"}

    # gateway CA
    def ensure_ssh_gateway_ca(self):
        self.gateway_ca = "ssh-ed25519-CA AAAA cf-ca"
        return self.gateway_ca

    # serial lists
    def get_serial_list(self, name):
        return self.serial_lists.get(name)

    def create_serial_list(self, name, serials):
        lst = {"id": f"list-{name}", "name": name, "items": list(serials)}
        self.serial_lists[name] = lst
        return lst

    def set_serial_list_items(self, list_id, serials):
        for lst in self.serial_lists.values():
            if lst["id"] == list_id:
                lst["items"] = list(serials)
        return {}

    # raw api (posture rules / devices)
    def _api(self, method, path, body=None):
        self._api_calls.append((method, path, body))
        if path.endswith("/devices/posture") and method == "GET":
            return self.posture_rules
        if path.endswith("/devices/posture") and method == "POST":
            rule = {"id": "rule-1", **(body or {})}
            self.posture_rules.append(rule)
            return rule
        if path.endswith("/devices") and method == "GET":
            return []
        return {}


def fake_keygen(cmd):
    """Simulate ssh-keygen file creation for keypair + host-cert signing."""
    if cmd and cmd[0] == "ssh-keygen":
        if "-f" in cmd:
            keypath = Path(cmd[cmd.index("-f") + 1])
            keypath.write_text("PRIVKEY")
            keypath.with_suffix(keypath.suffix + ".pub").write_text("ssh-ed25519 AAAA host")
            (Path(str(keypath) + ".pub")).write_text("ssh-ed25519 AAAA host")
        if "-s" in cmd and "-h" in cmd:
            pub = Path(cmd[-1])  # the .pub being signed
            cert = Path(str(pub).replace(".pub", "-cert.pub"))
            cert.write_text("ssh-ed25519-cert host-cert")
    return 0, "", ""


@pytest.fixture
def admin_home(tmp_path, monkeypatch):
    d = tmp_path / "ca"
    monkeypatch.setattr(enroll, "HOST_CA_DIR", d)
    monkeypatch.setattr(enroll, "HOST_CA_KEY", d / "host_ca")
    monkeypatch.setattr(enroll, "HOST_CA_PUB", d / "host_ca.pub")
    monkeypatch.setattr(admin, "ADMIN_DIR", d)
    monkeypatch.setattr(admin, "ADMIN_SERIAL_FILE", d / "admin-serial")
    monkeypatch.setattr(admin, "KNOWN_HOSTS", d / "known_hosts")
    return d


# ── enroll ────────────────────────────────────────────────────────────────


def test_enroll_box_produces_full_bundle(admin_home):
    mgr = FakeMgr()
    dns = []
    res = enroll.enroll_box(
        "33CXM94",
        mgr,
        connect_token_id="ctok",
        admin_pubkey="ssh-ed25519 ADMINKEY",
        workdir=admin_home,
        run=fake_keygen,
        dns_create=lambda n, c: dns.append((n, c)),
    )
    b = res.bundle
    for k in ("tunnel_token", "admin_pubkey", "host_key", "host_cert", "hostname", "tunnel_id"):
        assert b[k]
    assert b["admin_pubkey"] == "ssh-ed25519 ADMINKEY"
    assert b["hostname"] == "33cxm94-rs.sddc.info"
    assert mgr.apps.get("33cxm94-rs.sddc.info")  # self-hosted app created
    assert mgr.policies and mgr.policies[0]["tokens"] == ["ctok"]
    assert dns and dns[0][0] == "33cxm94-rs.sddc.info"  # CNAME requested


def test_enroll_idempotent_tunnel_reuse(admin_home):
    mgr = FakeMgr()
    enroll.enroll_box("T1", mgr, connect_token_id="c", admin_pubkey="k", workdir=admin_home, run=fake_keygen)
    res2 = enroll.enroll_box("T1", mgr, connect_token_id="c", admin_pubkey="k", workdir=admin_home, run=fake_keygen)
    assert any("exists" in a for a in res2.actions)
    assert len(mgr.tunnels) == 1


def test_ensure_connect_token_creates_then_reuses():
    mgr = FakeMgr()
    tid, new = enroll.ensure_connect_token(mgr)
    assert new and new["CF_ACCESS_CLIENT_ID"].endswith(".access")
    tid2, new2 = enroll.ensure_connect_token(mgr)
    assert tid2 == tid and new2 is None  # reused, no new secret


# ── bundle ────────────────────────────────────────────────────────────────


def test_bundle_rejects_api_token():
    with pytest.raises(ValueError):
        bundle.seal_bundle({"tunnel_token": "t", "api_token": "SECRET"})


def test_bundle_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(paths, "STATE_DIR", tmp_path / "run")
    monkeypatch.setattr(paths, "SSH_RS_DIR", tmp_path / "ssh")
    monkeypatch.setattr(paths, "TUNNEL_TOKEN_FILE", tmp_path / "cfg" / "tunnel-token")
    monkeypatch.setattr(paths, "ADMIN_PUBKEY", tmp_path / "cfg" / "admin_pubkey")
    monkeypatch.setattr(paths, "HOST_KEY", tmp_path / "ssh" / "host_key")
    monkeypatch.setattr(paths, "HOST_CERT", tmp_path / "ssh" / "host_key-cert.pub")
    monkeypatch.setattr(paths, "ROLE_FILE", tmp_path / "cfg" / "role")
    monkeypatch.setattr(paths, "ENROLL_META", tmp_path / "cfg" / "enroll.json")
    js = bundle.seal_bundle(
        {
            "tunnel_token": "TKN",
            "admin_pubkey": "ssh-ed25519 ADMINKEY",
            "host_key": "PRIV",
            "host_cert": "CERT",
            "hostname": "x-rs.sddc.info",
            "tunnel_id": "tid",
        }
    )
    summary = bundle.consume_bundle(js)
    assert summary["hostname"] == "x-rs.sddc.info"
    assert (tmp_path / "cfg" / "tunnel-token").read_text().strip() == "TKN"
    assert (tmp_path / "cfg" / "admin_pubkey").read_text().strip() == "ssh-ed25519 ADMINKEY"
    assert (tmp_path / "ssh" / "host_key").stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "cfg" / "role").read_text().strip() == "support"


def _bundle_paths(monkeypatch, tmp_path):
    cfg = tmp_path / "cfg"
    ssh = tmp_path / "ssh"
    monkeypatch.setattr(paths, "CONFIG_DIR", cfg)
    monkeypatch.setattr(paths, "STATE_DIR", tmp_path / "run")
    monkeypatch.setattr(paths, "SSH_RS_DIR", ssh)
    monkeypatch.setattr(paths, "TUNNEL_TOKEN_FILE", cfg / "tunnel-token")
    monkeypatch.setattr(paths, "ADMIN_PUBKEY", cfg / "admin_pubkey")
    monkeypatch.setattr(paths, "HOST_KEY", ssh / "host_key")
    monkeypatch.setattr(paths, "HOST_CERT", ssh / "host_key-cert.pub")
    monkeypatch.setattr(paths, "ROLE_FILE", cfg / "role")
    monkeypatch.setattr(paths, "ENROLL_META", cfg / "enroll.json")
    return cfg, ssh


def test_consume_bundle_lays_idempotent_files_before_identity(monkeypatch, tmp_path):
    """Crash-recovery ordering: a crash at the host-key write must leave the
    idempotent material down but NEITHER identity-locking file, so the next
    bootstrap re-onboards (or signed-recovers) instead of wedging half-claimed."""
    _bundle_paths(monkeypatch, tmp_path)
    real_write = bundle._write

    def _crash_at_host_key(path, content, mode):
        if path == paths.HOST_KEY:
            raise OSError("simulated crash mid-layout")
        real_write(path, content, mode)

    monkeypatch.setattr(bundle, "_write", _crash_at_host_key)
    js = bundle.seal_bundle(
        {
            "tunnel_token": "TKN",
            "admin_pubkey": "ssh-ed25519 ADMINKEY",
            "host_key": "PRIV",
            "hostname": "x-rs.sddc.info",
            "tunnel_id": "tid",
        }
    )
    with pytest.raises(OSError):
        bundle.consume_bundle(js)
    # idempotent files already landed ...
    assert paths.ADMIN_PUBKEY.exists() and paths.ROLE_FILE.exists() and paths.ENROLL_META.exists()
    # ... but no identity-locking material, and the box reads as not enrolled
    assert not paths.HOST_KEY.exists() and not paths.TUNNEL_TOKEN_FILE.exists()
    assert not paths.is_enrolled()


def test_guard_secret_perms_tightens_loose_token_file(monkeypatch, tmp_path):
    """A 0o644 token/host-key file is healed to 0o600 with a one-line warning."""
    import os as _os

    monkeypatch.setattr(paths, "AUDIT_LOG", tmp_path / "audit.log")
    monkeypatch.setattr(paths, "CONFIG_DIR", tmp_path / "cfg")
    f = tmp_path / "tunnel-token"
    f.write_text("TKN\n")
    _os.chmod(f, 0o644)
    assert bundle.read_secret(f) == "TKN\n"
    assert (f.stat().st_mode & 0o777) == 0o600
    assert "perms-fix" in (tmp_path / "audit.log").read_text()
    # already tight: nothing to do, no second warning
    assert bundle.guard_secret_perms(f) is False


# ── admin singleton ───────────────────────────────────────────────────────


def test_singleton_creates_list_and_posture(admin_home):
    mgr = FakeMgr()
    pid = admin.ensure_serial_singleton(mgr, "TAG1", allow_replace=False)
    assert mgr.serial_lists[admin.SERIAL_POSTURE_LIST]["items"] == ["TAG1"]
    assert pid == "rule-1"
    assert (admin_home / "admin-serial").read_text().strip() == "TAG1"


def test_singleton_fail_closed_on_different_serial(admin_home):
    mgr = FakeMgr()
    admin.ensure_serial_singleton(mgr, "TAG1", allow_replace=False)
    with pytest.raises(admin.SingletonViolation):
        admin.ensure_serial_singleton(mgr, "TAG2", allow_replace=False)
    # list still holds exactly the original
    assert mgr.serial_lists[admin.SERIAL_POSTURE_LIST]["items"] == ["TAG1"]


def test_singleton_rotate_replaces(admin_home):
    mgr = FakeMgr()
    admin.ensure_serial_singleton(mgr, "TAG1", allow_replace=False)
    admin.ensure_serial_singleton(mgr, "TAG2", allow_replace=True)
    assert mgr.serial_lists[admin.SERIAL_POSTURE_LIST]["items"] == ["TAG2"]


def test_list_boxes_filters_and_flags_calling_in(admin_home):
    mgr = FakeMgr()
    mgr.tunnels["sddc-support-A"] = FakeTunnel("t1", "sddc-support-A", conns=2)
    mgr.tunnels["sddc-support-B"] = FakeTunnel("t2", "sddc-support-B", conns=0)
    mgr.tunnels["unrelated"] = FakeTunnel("t3", "unrelated", conns=5)
    boxes = admin.list_boxes(mgr)
    tags = {b["tag"]: b["calling_in"] for b in boxes}
    assert tags == {"A": True, "B": False}


def test_connect_argv_uses_cloudflared_proxy_no_pin(admin_home):
    argv = admin.connect_argv("A")
    joined = " ".join(argv)
    assert "ProxyCommand=cloudflared access ssh --hostname a-rs.sddc.info" in joined
    assert "StrictHostKeyChecking=yes" in joined
    assert "rsupport@a-rs.sddc.info" in joined
    assert not any(a.isdigit() and len(a) in (4, 6) for a in argv)  # no PIN on argv


def test_connect_env_sets_cloudflared_service_token_names(monkeypatch):
    """`cloudflared access ssh` reads the service token from TUNNEL_SERVICE_TOKEN_*
    (not CF_ACCESS_*); connect_env must export those names or the WebSocket
    upgrade falls back to browser auth and fails ("bad handshake")."""
    from sddc import creds

    monkeypatch.setattr(
        creds,
        "get_credential",
        lambda k: {"CF_ACCESS_CLIENT_ID": "cid.access", "CF_ACCESS_CLIENT_SECRET": "sec"}.get(k),
    )
    env = admin.connect_env()
    assert env["TUNNEL_SERVICE_TOKEN_ID"] == "cid.access"
    assert env["TUNNEL_SERVICE_TOKEN_SECRET"] == "sec"
    # the CF_ACCESS_* names stay too (HTTP-header form, harmless)
    assert env["CF_ACCESS_CLIENT_ID"] == "cid.access"


# ── connector artifacts ───────────────────────────────────────────────────


def test_exec_argv_is_noninteractive_and_carries_command(admin_home):
    argv = admin.exec_argv("abc")
    full = [*argv, "uptime"]
    joined = " ".join(full)
    assert "-T" in argv  # no PTY
    assert "BatchMode=yes" in joined  # never an interactive fallback
    assert "ProxyCommand=cloudflared access ssh --hostname abc-rs.sddc.info" in joined
    assert "StrictHostKeyChecking=yes" in joined
    assert "ControlMaster" not in joined  # stateless: each exec is its own channel
    assert full[-1] == "uptime"  # command is the final arg (-> SSH_ORIGINAL_COMMAND)
    # the PIN is NEVER on argv (it travels on stdin)
    assert not any(a.isdigit() and len(a) in (4, 6) for a in full)


def test_render_sshd_config_is_isolated_keys_only():
    cfg = connector.render_sshd_config()
    assert "ListenAddress 127.0.0.1:2222" in cfg
    assert "PasswordAuthentication no" in cfg
    assert "AuthorizedKeysFile" in cfg and "/etc/ssh/rs/authorized_keys" in cfg
    assert "ForceCommand" in cfg


def test_render_sudoers_static_is_console_and_verify_pin_only():
    """The bootstrap-written static sudoers stays MINIMAL: console arm/inspect +
    rsupport verify-pin. The full-sudo grant is deliberately NOT here (it is
    session-scoped, written by the ctl on enable), so a skipped/failed bootstrap
    can never leave a permanent full grant on disk, and never strand the box
    without one either (every enable re-establishes it)."""
    s = connector.render_sudoers("delladmin")
    console_line = next(ln for ln in s.splitlines() if ln.startswith("delladmin"))
    assert "verify-pin" not in console_line
    assert "enable" in console_line and "disable" in console_line
    assert "rsupport ALL=(root) NOPASSWD:" in s and "verify-pin" in s
    # the permanent full grant must NOT be in the static, bootstrap-written file
    assert "ALL=(ALL) NOPASSWD: ALL" not in s


def test_session_sudoers_template_grants_full_sudo_to_support_account():
    """The session-scoped grant (written by the ctl on enable) is the ONE place
    the support account gets full sudo, and it names the support account."""
    from sddc.remote import ctl_impl

    body = ctl_impl._render_session_sudoers()
    assert f"{paths.RSUPPORT_USER} ALL=(ALL) NOPASSWD: ALL" in body
    assert "{" not in body and "}" not in body  # no unrendered placeholder


def test_install_engine_copies_stdlib_and_launchers(tmp_path):
    pkg = connector.install_engine(dest_lib=tmp_path)
    assert (pkg / "ctl_impl.py").exists()
    assert (pkg / "gate_impl.py").exists()
    assert (pkg / "paths.py").exists()
    assert (tmp_path / "sddc-remote-ctl").exists()
    assert (tmp_path / "sddc-remote-gate").exists()
    # launcher is executable
    assert (tmp_path / "sddc-remote-ctl").stat().st_mode & 0o111


def _support_paths(monkeypatch, tmp_path):
    """Redirect every box-side path into tmp_path (shared by bootstrap tests)."""
    cfg = tmp_path / "cfg"
    ssh = tmp_path / "ssh"
    monkeypatch.setattr(paths, "TEST_MODE", True)
    monkeypatch.setattr(paths, "CONFIG_DIR", cfg)
    monkeypatch.setattr(paths, "ENROLL_META", cfg / "enroll.json")
    monkeypatch.setattr(paths, "TUNNEL_TOKEN_FILE", cfg / "tunnel-token")
    monkeypatch.setattr(paths, "ADMIN_PUBKEY", cfg / "admin_pubkey")
    monkeypatch.setattr(paths, "ROLE_FILE", cfg / "role")
    monkeypatch.setattr(paths, "PENDING_BUNDLE", cfg / "pending-bundle.json")
    monkeypatch.setattr(paths, "SESSION_FILE", tmp_path / "run" / "session.json")
    monkeypatch.setattr(paths, "STATE_DIR", tmp_path / "run")
    monkeypatch.setattr(paths, "LOCK_FILE", tmp_path / "run" / "ctl.lock")
    monkeypatch.setattr(paths, "SSH_RS_DIR", ssh)
    monkeypatch.setattr(paths, "HOST_KEY", ssh / "host_key")
    monkeypatch.setattr(paths, "AUTHORIZED_KEYS", ssh / "authorized_keys")
    return cfg, ssh


def _write_registration(cfg, ssh):
    """Lay down the full registration material (paths.is_enrolled() -> True)."""
    cfg.mkdir(parents=True, exist_ok=True)
    ssh.mkdir(parents=True, exist_ok=True)
    (cfg / "tunnel-token").write_text("TKN\n")
    (cfg / "enroll.json").write_text('{"hostname": "abc123-rs.sddc.info", "tunnel_id": "tid"}\n')
    (cfg / "admin_pubkey").write_text("ssh-ed25519 ADMINKEY\n")
    (ssh / "host_key").write_text("HOSTKEY\n")


def test_support_bootstrap_never_touches_cloudflare(monkeypatch, tmp_path):
    """A support box holds no Cloudflare key: its bootstrap path must never build
    a Cloudflare client, and when registration fails it prints customer-facing
    guidance (no admin-side instructions)."""
    from click.testing import CliRunner

    from sddc.commands import remote as rcmd
    from sddc.remote import connector as conn

    _support_paths(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    def _boom(*a, **k):
        raise AssertionError("support bootstrap must not touch Cloudflare")

    monkeypatch.setattr(rcmd, "_mgr", _boom)
    monkeypatch.setattr(rcmd, "_load_creds", lambda: None)
    monkeypatch.setattr(rcmd, "_self_onboard_via_worker", lambda: False)
    monkeypatch.setattr(rcmd, "_safe_service_tag", lambda: "TESTTAG")
    monkeypatch.setattr(conn, "install_engine", lambda: None)

    res = CliRunner().invoke(rcmd.remote, ["bootstrap", "--role", "support"])
    assert res.exit_code == 0, res.output
    assert "remote support could not be set up" in res.output
    assert "re-run bootstrap.sh" in res.output
    # Customer-facing only: never leak operator-side instructions.
    assert "ADMIN box" not in res.output and "admin box" not in res.output
    assert "sddc remote enroll" not in res.output


def test_support_bootstrap_consumes_a_pending_bundle(monkeypatch, tmp_path):
    """When a sealed enrollment file was provided, the support bootstrap
    consumes it (still no Cloudflare client) and reports support ready."""
    from click.testing import CliRunner

    from sddc.commands import remote as rcmd
    from sddc.remote import connector as conn

    cfg, _ssh = _support_paths(monkeypatch, tmp_path)
    cfg.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    paths.PENDING_BUNDLE.write_text("{}")  # a bundle is waiting

    def _boom(*a, **k):
        raise AssertionError("support bootstrap must not touch Cloudflare")

    consumed = {}
    monkeypatch.setattr(rcmd, "_mgr", _boom)
    monkeypatch.setattr(rcmd, "_load_creds", lambda: None)
    monkeypatch.setattr(rcmd, "_self_onboard_via_worker", lambda: False)
    monkeypatch.setattr(rcmd, "_box_setup_privileged", lambda p: consumed.update(path=p))
    monkeypatch.setattr(conn, "install_engine", lambda: None)

    res = CliRunner().invoke(rcmd.remote, ["bootstrap", "--role", "support"])
    assert res.exit_code == 0, res.output
    assert consumed.get("path") == paths.PENDING_BUNDLE
    assert "remote support is set up" in res.output


def test_support_bootstrap_self_onboards_via_worker(monkeypatch, tmp_path):
    """The support path self-registers via the Worker (one HTTPS POST, no CF
    client) and consumes the returned bundle."""
    from click.testing import CliRunner

    from sddc.commands import remote as rcmd
    from sddc.remote import connector as conn

    _support_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()

    def _boom(*a, **k):
        raise AssertionError("self-onboard must not touch Cloudflare")

    monkeypatch.setattr(rcmd, "_mgr", _boom)
    monkeypatch.setattr(rcmd, "_load_creds", lambda: None)
    monkeypatch.setattr(conn, "install_engine", lambda: None)
    monkeypatch.setattr(rcmd, "_safe_service_tag", lambda: "abc123")

    consumed = {}

    # Stub the Worker so no real network + no ssh-keygen is needed.
    def _fake_onboard():
        from sddc.remote import bundle as bundle_mod

        consumed["bundle"] = bundle_mod.seal_bundle(
            {
                "tunnel_token": "tok",
                "admin_pubkey": "ssh-ed25519 AAAAadmin",
                "host_key": "PRIVATE",
                "hostname": "abc123-rs.sddc.info",
                "tunnel_id": "tid",
            }
        )
        return True

    monkeypatch.setattr(rcmd, "_self_onboard_via_worker", _fake_onboard)
    res = CliRunner().invoke(rcmd.remote, ["bootstrap", "--role", "support"])
    assert res.exit_code == 0, res.output
    assert "remote support is set up" in res.output
    assert '"tunnel_token": "tok"' in consumed["bundle"]
    assert "host_cert" not in consumed["bundle"]  # no CA cert on the onboard path


def test_support_bootstrap_clears_phantom_session_then_registers(monkeypatch, tmp_path):
    """The live wedge from the field: `support enable` ran BEFORE the box was
    registered, so a useless session blocked bootstrap's preserve-active path
    forever. Re-running bootstrap must clear the phantom and register."""
    from click.testing import CliRunner

    from sddc.commands import remote as rcmd
    from sddc.remote import connector as conn
    from sddc.remote import ctl_impl

    cfg, ssh = _support_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    # Arm a session WITHOUT any registration (the field wedge).
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "admin_pubkey").write_text("ssh-ed25519 ADMINKEY\n")
    ctl_impl.enable()
    assert paths.SESSION_FILE.exists()

    monkeypatch.setattr(rcmd, "_mgr", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no CF")))
    monkeypatch.setattr(rcmd, "_load_creds", lambda: None)
    monkeypatch.setattr(conn, "install_engine", lambda: None)
    registered = {}
    monkeypatch.setattr(rcmd, "_self_onboard_via_worker", lambda: registered.setdefault("ran", True))

    res = CliRunner().invoke(rcmd.remote, ["bootstrap", "--role", "support"])
    assert res.exit_code == 0, res.output
    assert "clearing an unusable support session" in res.output
    assert not paths.SESSION_FILE.exists()  # phantom torn down
    assert registered.get("ran") is True  # and registration proceeded
    assert "remote support is set up" in res.output


def test_support_bootstrap_preserves_live_registered_session(monkeypatch, tmp_path):
    """A registered box with an active session is a support engineer possibly
    mid-connection: bootstrap must NOT re-register or drop the session, but it
    MUST still re-assert the units + sudoers (non-disruptive). The field defect
    (2026-06-13) was the opposite: a live box kept current engine code but a
    STALE sudoers forever because this path ran with units=False."""
    from click.testing import CliRunner

    from sddc.commands import remote as rcmd
    from sddc.remote import connector as conn
    from sddc.remote import ctl_impl

    cfg, ssh = _support_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    _write_registration(cfg, ssh)
    ctl_impl.enable()

    monkeypatch.setattr(rcmd, "_load_creds", lambda: None)
    monkeypatch.setattr(conn, "install_engine", lambda: None)
    refreshed = {}
    monkeypatch.setattr(rcmd, "_refresh_stack", lambda *, units: refreshed.update(units=units))
    monkeypatch.setattr(
        rcmd,
        "_self_onboard_via_worker",
        lambda: (_ for _ in ()).throw(AssertionError("must not re-register a live box")),
    )

    res = CliRunner().invoke(rcmd.remote, ["bootstrap", "--role", "support"])
    assert res.exit_code == 0, res.output
    assert "preserved" in res.output
    assert refreshed.get("units") is True  # units + sudoers re-asserted, not skipped
    assert paths.SESSION_FILE.exists()  # session untouched


def test_support_bootstrap_reregisters_after_upstream_revocation(monkeypatch, tmp_path):
    """Registered locally but revoked upstream (the service definitively says
    so): bootstrap wipes the stale material and registers again. A network
    error must NEVER count as revoked."""
    from click.testing import CliRunner

    from sddc.commands import remote as rcmd
    from sddc.remote import connector as conn

    cfg, ssh = _support_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    _write_registration(cfg, ssh)

    monkeypatch.setattr(rcmd, "_load_creds", lambda: None)
    monkeypatch.setattr(conn, "install_engine", lambda: None)
    monkeypatch.setattr(rcmd, "_registration_revoked", lambda: True)
    reran = {}
    monkeypatch.setattr(rcmd, "_self_onboard_via_worker", lambda: reran.setdefault("ran", True))

    res = CliRunner().invoke(rcmd.remote, ["bootstrap", "--role", "support"])
    assert res.exit_code == 0, res.output
    assert "revoked" in res.output
    assert not paths.TUNNEL_TOKEN_FILE.exists()  # stale token wiped
    assert paths.HOST_KEY.exists()  # the device identity is KEPT
    assert reran.get("ran") is True


def test_support_bootstrap_migrates_retired_hostname_scheme(monkeypatch, tmp_path):
    """A box registered under the retired 2-label `<tag>.rs.sddc.info` (no edge
    cert) must re-onboard on a plain bootstrap.sh run so the Worker migrates it
    to the current 1-label hostname - no manual deregister."""
    from click.testing import CliRunner

    from sddc.commands import remote as rcmd
    from sddc.remote import connector as conn

    cfg, ssh = _support_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    cfg.mkdir(parents=True, exist_ok=True)
    ssh.mkdir(parents=True, exist_ok=True)
    (cfg / "tunnel-token").write_text("TKN\n")
    (cfg / "enroll.json").write_text('{"hostname": "abc123.rs.sddc.info", "tunnel_id": "tid"}\n')
    (cfg / "admin_pubkey").write_text("ssh-ed25519 ADMINKEY\n")
    (ssh / "host_key").write_text("HOSTKEY\n")

    monkeypatch.setattr(rcmd, "_load_creds", lambda: None)
    monkeypatch.setattr(conn, "install_engine", lambda: None)
    monkeypatch.setattr(rcmd, "_registration_revoked", lambda: False)
    migrated = {}
    monkeypatch.setattr(rcmd, "_self_onboard_via_worker", lambda: migrated.setdefault("ran", True))

    # sanity: the recorded 2-label hostname is detected as stale vs the 1-label scheme
    assert rcmd._hostname_scheme_stale() is True
    res = CliRunner().invoke(rcmd.remote, ["bootstrap", "--role", "support"])
    assert res.exit_code == 0, res.output
    assert "migrating this device to the current support hostname" in res.output
    assert migrated.get("ran") is True


def test_current_hostname_scheme_is_not_stale(monkeypatch, tmp_path):
    """A box already on the 1-label scheme is not flagged for migration."""
    from sddc.commands import remote as rcmd

    cfg, ssh = _support_paths(monkeypatch, tmp_path)
    _write_registration(cfg, ssh)  # writes the current <tag>-rs.sddc.info hostname
    assert rcmd._hostname_scheme_stale() is False


def test_registration_revoked_is_false_on_network_error(monkeypatch, tmp_path):
    """Drift detection fails safe: unreachable service = assume registered."""
    from sddc.commands import remote as rcmd

    _support_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(rcmd, "_box_tag", lambda: "abc123")

    def _fail(*a, **k):
        raise OSError("no route to host")

    monkeypatch.setattr("urllib.request.urlopen", _fail)
    assert rcmd._registration_revoked() is False


def test_box_tag_priority_and_fallbacks(monkeypatch, tmp_path):
    """Identity priority: existing registration > service tag > machine-id."""
    from sddc.commands import remote as rcmd

    cfg, ssh = _support_paths(monkeypatch, tmp_path)
    # 1. an existing registration's hostname prefix always wins
    _write_registration(cfg, ssh)
    monkeypatch.setattr(rcmd, "_safe_service_tag", lambda: "OTHERTAG")
    assert rcmd._box_tag() == "abc123"
    # 2. service tag (lowercased) when not registered
    paths.ENROLL_META.unlink()
    assert rcmd._box_tag() == "othertag"
    # 3. machine-id fallback so registration never silently skips (the field
    #    failure: a box with unreadable DMI serial printed nothing and skipped)
    monkeypatch.setattr(rcmd, "_safe_service_tag", lambda: None)
    tag = rcmd._box_tag()
    if Path("/etc/machine-id").exists():
        assert tag is not None and tag.startswith("mid") and len(tag) == 15
    else:
        assert tag is None


def test_sign_recovery_roundtrip(monkeypatch, tmp_path):
    """The recovery proof verifies against the host public key with the exact
    canonical string the Worker checks."""
    import base64 as b64
    import subprocess as sp

    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives.serialization import load_ssh_public_key

    from sddc.commands import remote as rcmd

    cfg, ssh = _support_paths(monkeypatch, tmp_path)
    ssh.mkdir(parents=True, exist_ok=True)
    sp.run(
        ["ssh-keygen", "-t", "ed25519", "-f", str(paths.HOST_KEY), "-N", "", "-C", "t"],
        check=True,
        capture_output=True,
    )
    rec = rcmd._sign_recovery("abc123")
    assert rec is not None and isinstance(rec["ts"], int)
    pub = load_ssh_public_key(Path(str(paths.HOST_KEY) + ".pub").read_bytes())
    msg = f"sddc-onboard-recover|abc123|{rec['ts']}".encode()
    pub.verify(b64.b64decode(rec["sig"]), msg)  # raises on mismatch


def test_onboard_box_persists_key_before_post_and_sends_recovery(monkeypatch, tmp_path):
    """The host key must exist at its durable home BEFORE the network call (a
    failed POST then retries with the SAME identity), and the request carries
    the recovery proof so a half-registered tag heals on re-run."""
    pytest.importorskip("cryptography")

    from sddc.commands import remote as rcmd

    cfg, ssh = _support_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(paths, "LIB_DIR", tmp_path / "lib")
    monkeypatch.setattr(rcmd, "_safe_service_tag", lambda: "abc123")

    seen = {}

    class _Resp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _fake_urlopen(req, timeout=None):
        assert paths.HOST_KEY.exists(), "host key must persist BEFORE the POST"
        seen["body"] = json.loads(req.data.decode())
        return _Resp(
            json.dumps(
                {
                    "ok": True,
                    "hostname": "abc123-rs.sddc.info",
                    "tunnel_id": "tid",
                    "tunnel_token": "tok",
                    "admin_pubkey": "ssh-ed25519 AAAAadmin",
                }
            ).encode()
        )

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    assert rcmd._onboard_box() == 0
    assert seen["body"]["service_tag"] == "abc123"
    assert seen["body"]["host_pubkey"].startswith("ssh-ed25519 ")
    assert "recover" in seen["body"]  # proof-of-possession travels along
    # The bundle landed: the box is now fully registered.
    assert paths.is_enrolled()
    assert (cfg / "tunnel-token").read_text().strip() == "tok"


def test_onboard_box_409_message_is_customer_facing(monkeypatch, tmp_path):
    """A refused identity prints customer guidance, never admin-side commands."""
    import urllib.error

    from click.testing import CliRunner

    from sddc.commands import remote as rcmd

    _support_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(rcmd, "_safe_service_tag", lambda: "abc123")

    def _409(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 409, "conflict", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr("urllib.request.urlopen", _409)
    res = CliRunner().invoke(rcmd.onboard_box_cmd, [])
    assert res.exit_code == 1
    assert "support contact" in res.output
    assert "sddc remote admin" not in res.output


def test_mint_support_token_adds_dns_scope_when_zone_given(monkeypatch):
    from sddc.cloudflare import token_mint

    catalogue = [
        {"id": "g-tun", "name": "Cloudflare Tunnel Write"},
        {"id": "g-app", "name": "Access: Apps and Policies Write"},
        {"id": "g-tok", "name": "Access: Service Tokens Write"},
        {"id": "g-org", "name": "Access: Organizations, Identity Providers, and Groups Write"},
        {"id": "g-zt", "name": "Zero Trust Write"},
        {"id": "g-pos", "name": "Access: Device Posture Write"},
        {"id": "g-dns", "name": "DNS Write"},
    ]
    captured = {}

    class _Resp:
        def json(self):
            return {"success": True, "result": {"id": "tid", "name": token_mint.TOKEN_NAME, "value": "v"}}

    def _post(url, headers=None, json=None, timeout=None):
        captured["body"] = json
        return _Resp()

    class _Client:
        is_global_api_key = True
        sdk = type("S", (), {"base_url": "https://api.cloudflare.com/client/v4"})()

        def require_account_id(self):
            return "acct"

        def get_auth_headers(self):
            return {}

    monkeypatch.setattr(token_mint, "list_permission_groups", lambda c: catalogue)
    monkeypatch.setattr(token_mint.httpx, "post", _post)
    token_mint.mint_support_token(_Client(), zone_id="zone123")
    policies = captured["body"]["policies"]
    assert len(policies) == 2  # account policy + zone DNS policy
    dns_policy = policies[1]
    assert "com.cloudflare.api.account.zone.zone123" in dns_policy["resources"]
    assert {"id": "g-dns"} in dns_policy["permission_groups"]


def test_sshd_config_omits_host_certificate_when_absent(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "HOST_CERT", tmp_path / "nope-cert.pub")  # does not exist
    cfg = connector.render_sshd_config()
    assert "HostKey" in cfg
    assert "HostCertificate" not in cfg
    # and present when forced (the CA-signed manual path)
    assert "HostCertificate" in connector.render_sshd_config(with_cert=True)


def test_consume_bundle_without_host_cert(monkeypatch, tmp_path):
    cfg = tmp_path / "cfg"
    ssh = tmp_path / "ssh"
    monkeypatch.setattr(paths, "CONFIG_DIR", cfg)
    monkeypatch.setattr(paths, "SSH_RS_DIR", ssh)
    monkeypatch.setattr(paths, "STATE_DIR", tmp_path / "run")
    for attr, p in {
        "TUNNEL_TOKEN_FILE": cfg / "tunnel-token",
        "ADMIN_PUBKEY": cfg / "admin_pubkey",
        "HOST_KEY": ssh / "host_key",
        "HOST_CERT": ssh / "host_key-cert.pub",
        "ROLE_FILE": cfg / "role",
        "ENROLL_META": cfg / "enroll.json",
    }.items():
        monkeypatch.setattr(paths, attr, p)
    js = bundle.seal_bundle(
        {
            "tunnel_token": "t",
            "admin_pubkey": "ssh-ed25519 A",
            "host_key": "PRIV",
            "hostname": "h-rs.sddc.info",
            "tunnel_id": "id",
        }
    )
    bundle.consume_bundle(js)
    assert paths.HOST_KEY.exists()
    assert not paths.HOST_CERT.exists()  # no cert written when absent


def test_admin_pin_tofu_then_fail_closed_then_rekey(monkeypatch, tmp_path):
    monkeypatch.setattr(admin, "ADMIN_DIR", tmp_path)
    monkeypatch.setattr(admin, "PINNED_HOSTS", tmp_path / "pinned.json")
    keys = {"abc": "ssh-ed25519 ORIGINAL"}
    monkeypatch.setattr(admin, "read_host_pubkey", lambda tag, dns_read=None: keys["abc"])
    first = admin.pin_host_key("abc")
    assert first["action"] == "pinned"
    assert admin.pin_host_key("abc")["action"] == "unchanged"
    keys["abc"] = "ssh-ed25519 CHANGED"
    with pytest.raises(admin.HostKeyMismatch):
        admin.pin_host_key("abc")  # fail closed on change
    assert admin.pin_host_key("abc", rekey=True)["action"] == "rekeyed"


def test_write_known_hosts_has_ca_line_and_pins(monkeypatch, tmp_path):
    monkeypatch.setattr(admin, "ADMIN_DIR", tmp_path)
    monkeypatch.setattr(admin, "KNOWN_HOSTS", tmp_path / "known_hosts")
    monkeypatch.setattr(admin, "PINNED_HOSTS", tmp_path / "pinned.json")
    (tmp_path / "pinned.json").write_text('{"abc": "ssh-ed25519 PINNED"}')
    admin.write_known_hosts("ssh-ed25519 CAKEY")
    text = (tmp_path / "known_hosts").read_text()
    assert "@cert-authority *-rs.sddc.info ssh-ed25519 CAKEY" in text
    assert "abc-rs.sddc.info ssh-ed25519 PINNED" in text


def test_deregister_box_deletes_resources(monkeypatch):
    mgr = FakeMgr()
    mgr.create_tunnel("sddc-support-zz9")
    mgr.create_application("sddc-remote-zz9", "zz9-rs.sddc.info")

    def _del_tunnel(tid):
        mgr.tunnels = {k: v for k, v in mgr.tunnels.items() if v.id != tid}
        return True

    def _del_app(aid):
        mgr.apps = {k: v for k, v in mgr.apps.items() if v.id != aid}
        return True

    mgr.delete_tunnel = _del_tunnel
    mgr.delete_application = _del_app
    deleted_dns = []
    actions = enroll.deregister_box(mgr, "zz9", dns_delete=lambda n: deleted_dns.append(n))
    assert any("tunnel" in a for a in actions)
    assert any("access app" in a for a in actions)
    assert "zz9-rs.sddc.info" in deleted_dns and "_sddc-host.zz9-rs.sddc.info" in deleted_dns
    assert not mgr.tunnels and not mgr.apps
