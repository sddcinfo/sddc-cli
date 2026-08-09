"""`sddc remote`: on-demand SSH support over Cloudflare Zero Trust.

Two sides, one codebase:
- support box: `box-setup` (consume a bundle, install the isolated sshd +
  disabled connector + PIN gate), `support enable|disable|status`.
- admin box: `admin init|rotate|list|connect`, and `enroll` (provision a box's
  Cloudflare resources + emit its bundle).

Mutating box ops route through the root-owned ctl (installed binary via sudo, or
in-process when already root) so privilege stays narrow.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import click

from sddc.commands.remote_onboard_worker import onboard_worker_grp
from sddc.remote import paths


def _load_creds() -> None:
    """Load age-store creds into the env (a non-interactive bootstrap has no direnv)."""
    try:
        from sddc import creds

        creds.load_credentials_to_env()
    except Exception:
        pass


def _mgr():
    from sddc.cloudflare import AccessManager, get_client

    _load_creds()
    return AccessManager(get_client())


def _ctl(args: list[str], capture: bool = False) -> tuple[int, str]:
    """Invoke the root ctl: in-process when root/test, else via narrow sudo."""
    from sddc.remote import ctl_impl

    if paths.TEST_MODE or os.geteuid() == 0:
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ctl_impl.main(args)
        return rc, buf.getvalue().strip()
    if not paths.CTL_BIN.exists():
        raise click.ClickException("remote support is not installed on this device yet - re-run bootstrap.sh first.")
    # Capture stdout only: the ctl's stderr carries customer-facing reasons and
    # must keep flowing to the terminal.
    proc = subprocess.run(
        ["sudo", "-n", str(paths.CTL_BIN), *args],
        text=True,
        stdout=subprocess.PIPE if capture else None,
    )
    return proc.returncode, (proc.stdout or "").strip() if capture else ""


@click.group("remote")
def remote():
    """Remote support over Cloudflare Zero Trust (explicit, user-triggered)."""


# ── support box side ──────────────────────────────────────────────────────


@remote.group("support")
def support():
    """On-box support session control (the user explicitly turns this on)."""


@support.command("enable")
@click.option("--ttl", default=14400, show_default=True, help="Session hard expiry (seconds, default 4 h).")
def support_enable(ttl: int):
    """Turn remote support ON. Prints the 6-digit PIN to read to your support contact.

    The PIN appears only after the secure tunnel has actually connected, so a
    PIN in hand always means the support contact can reach this device.
    """
    click.echo("Starting remote support (connecting the secure tunnel)...")
    rc, out = _ctl(["enable", str(ttl)], capture=True)
    if rc != 0:
        # The ctl already printed the customer-facing reason on stderr.
        raise click.ClickException("remote support was NOT enabled (see the reason above)")
    pin = out.strip().splitlines()[-1] if out else "?"
    click.echo(click.style(f"Remote support ENABLED. PIN: {pin}", fg="green", bold=True))
    click.echo("Read this PIN to your support contact. Access stays locked until they enter it.")


@support.command("disable")
def support_disable():
    """Turn remote support OFF (also kills any active session)."""
    _ctl(["disable"])
    click.echo("Remote support disabled.")


@support.command("status")
def support_status():
    """Show the current support-session status (incl. stack health fields)."""
    rc, out = _ctl(["status"], capture=True)
    click.echo(out or "{}")


@support.command("audit")
@click.option("-n", "--lines", default=50, show_default=True, help="Trailing audit lines to show.")
def support_audit(lines: int):
    """Show the tail of the remote-support audit trail (enable/verify/disable/expiry)."""
    rc, out = _ctl(["audit", str(lines)], capture=True)
    click.echo(out or "(no audit records yet)")


@support.command("diagnose")
def support_diagnose():
    """Deep plain-text check of the support stack (units, tunnel, sshd, session)."""
    for line in _diagnose_lines():
        click.echo(line)


def _diagnose_lines() -> list[str]:
    """The diagnose body, returned as lines so it unit-tests without a TTY.

    Checks each unit's active state (with the last journal lines on failure),
    probes the connector /ready route and the support sshd port directly, and
    appends the ctl's session/health snapshot.
    """
    from sddc.remote import ctl_impl

    lines = [f"enrolled: {'yes' if paths.is_enrolled() else 'NO (re-run bootstrap.sh)'}"]
    for unit in (paths.CONNECTOR_UNIT, paths.SUPPORT_SSHD_UNIT):
        proc = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, check=False)
        state = (proc.stdout or "").strip() or "unknown"
        lines.append(f"unit {unit}: {state}")
        if state != "active":
            journal = subprocess.run(
                ["journalctl", "-u", unit, "-n", "20", "--no-pager"], capture_output=True, text=True, check=False
            )
            lines.extend(f"    {ln}" for ln in (journal.stdout or "").strip().splitlines())
    ready = ctl_impl._connector_ready()
    lines.append(f"connector /ready ({paths.CONNECTOR_METRICS_ADDR}): {'200 ok' if ready else 'not responding'}")
    listening = ctl_impl._sshd_listening()
    lines.append(f"support sshd port {paths.SUPPORT_SSHD_PORT}: {'listening' if listening else 'NOT listening'}")
    try:
        _rc, out = _ctl(["status"], capture=True)
    except click.ClickException as e:
        out = f'{{"error": "{e.message}"}}'
    lines.append(f"session: {out or '{}'}")
    return lines


@remote.command("box-setup")
@click.argument("bundle", type=click.Path(exists=True, dir_okay=False))
def box_setup(bundle: str):
    """Install the support stack from an enrollment bundle (needs root)."""
    from sddc.remote import bundle as bundle_mod
    from sddc.remote import connector

    data = Path(bundle).read_text()
    summary = bundle_mod.consume_bundle(data)
    connector.install_engine()
    _install_box_system(connector)
    click.echo(f"box-setup complete for {summary.get('hostname')} (connector installed, DISABLED).")


def _install_box_system(connector) -> None:
    """Write sshd/units/sudoers + ensure rsupport user. No-ops in TEST_MODE."""
    if paths.TEST_MODE:
        return
    # Loopback-only sshd; cloudflared's tunnel ingress (ssh://localhost:2222)
    # reaches it. Only the local connector can connect to it.
    paths.SSHD_DROPIN.write_text(connector.render_sshd_config(listen_addr="127.0.0.1"))
    Path(f"/etc/systemd/system/{paths.SUPPORT_SSHD_UNIT}").write_text(connector.render_support_sshd_unit())
    Path(f"/etc/systemd/system/{paths.CONNECTOR_UNIT}").write_text(connector.render_connector_unit())
    console_user = os.environ.get("SUDO_USER") or os.environ.get("USER", "delladmin")
    Path("/etc/sudoers.d/sddc-remote").write_text(connector.render_sudoers(console_user))
    subprocess.run(["useradd", "-r", "-m", "-s", "/bin/bash", paths.RSUPPORT_USER], check=False, capture_output=True)
    # useradd leaves the account LOCKED (`!` in shadow). The support sshd runs
    # UsePAM no, so sshd refuses a locked account even for pubkey auth
    # ("User rsupport not allowed because account is locked" -> Permission denied
    # (publickey), confirmed on a real box 2026-06-12). Set the field to `*`:
    # no password is ever valid (we want key-only) but the account is NOT locked,
    # so sshd admits it. NOT `usermod -U`, which would leave an EMPTY password.
    subprocess.run(["usermod", "-p", "*", paths.RSUPPORT_USER], check=False, capture_output=True)
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    # support sshd may run; connector stays DISABLED (never auto-start).
    subprocess.run(["systemctl", "enable", paths.SUPPORT_SSHD_UNIT], check=False)
    subprocess.run(["systemctl", "disable", paths.CONNECTOR_UNIT], check=False)


# ── admin box side ────────────────────────────────────────────────────────


@remote.group("admin")
def admin_grp():
    """Admin-device operations (the single authorized support device)."""


@admin_grp.command("init")
def admin_init():
    """Make THIS box the admin device (host CA + singleton serial posture)."""
    from sddc import creds
    from sddc.remote import admin

    try:
        result = admin.init(_mgr())
    except admin.SingletonViolation as e:
        raise click.ClickException(str(e)) from e
    # Record the admin pubkey in the store (each enrollment bundle carries it so
    # the target box authorizes this admin; published here as the canonical copy).
    creds.set_credentials({"SDDC_REMOTE_ADMIN_PUBKEY": admin.ensure_admin_key()})
    result["admin_pubkey_published"] = True
    # System-wide role marker so the :4443 console (a different user) shows the
    # admin card. Best-effort via sudo; the per-user marker already exists.
    rc = subprocess.run(
        ["sudo", "-n", "install", "-D", "-m", "0644", "/dev/stdin", str(paths.ROLE_FILE)],
        input="admin\n",
        text=True,
        capture_output=True,
    ).returncode
    result["system_role_marker"] = rc == 0
    click.echo(json.dumps(result, indent=2))


@admin_grp.command("rotate")
def admin_rotate():
    """Replace the recorded admin device with THIS one (revokes the prior)."""
    from sddc.remote import admin

    click.echo(json.dumps(admin.rotate(_mgr()), indent=2))


@admin_grp.command("list")
def admin_list():
    """List enrolled support boxes and which are calling in now."""
    from sddc.remote import admin

    boxes = admin.list_boxes(_mgr())
    click.echo(json.dumps(boxes, indent=2))


@admin_grp.command("connect")
@click.argument("tag")
def admin_connect(tag: str):
    """Open an SSH support session to a box (type the PIN at the prompt)."""
    from sddc.remote import admin, enroll
    from sddc.remote import bundle as bundle_mod

    bundle_mod.guard_secret_perms(admin.ADMIN_SSH_KEY)
    _load_creds()  # CF creds to read the box's pinned host key from its TXT
    try:
        pin = admin.pin_host_key(tag)
    except admin.HostKeyMismatch as e:
        raise click.ClickException(str(e)) from e
    if pin.get("action") == "pinned":
        click.echo(f"  pinned {tag} host key (first connect)")
    ca = enroll.HOST_CA_PUB.read_text() if enroll.HOST_CA_PUB.exists() else None
    admin.write_known_hosts(ca)
    argv = admin.connect_argv(tag)
    env = admin.connect_env()  # connect service token for cloudflared access ssh
    click.echo(f"Connecting to {enroll.target_hostname(tag)} (enter the PIN at the prompt)...")
    os.execvpe(argv[0], argv, env)


@admin_grp.command("exec")
@click.argument("tag")
@click.option("--command", "-c", required=True, help="Command to run on the box.")
@click.option(
    "--pin",
    default=None,
    help="Session PIN the operator read you (or set SDDC_REMOTE_PIN). Never goes on the box-side argv.",
)
@click.option("--timeout", default=120, show_default=True, help="Per-command timeout (seconds).")
def admin_exec(tag: str, command: str, pin: str | None, timeout: int):
    """Run ONE command on a box non-interactively and print its output.

    The scriptable sibling of `connect`: given the session PIN (the operator
    enabled support and read it to you), this drives the box from here with no
    interactive shell, so management can be fully automated. The PIN is fed on
    the SSH channel's stdin, never on argv; the command runs only after the
    box-side gate accepts the PIN. Exits with the remote command's status.
    """
    from sddc.remote import admin, enroll
    from sddc.remote import bundle as bundle_mod

    bundle_mod.guard_secret_perms(admin.ADMIN_SSH_KEY)
    pin = pin or os.environ.get("SDDC_REMOTE_PIN")
    if not pin:
        raise click.ClickException("a session PIN is required (--pin or SDDC_REMOTE_PIN)")
    _load_creds()
    try:
        admin.pin_host_key(tag)
    except admin.HostKeyMismatch as e:
        raise click.ClickException(str(e)) from e
    ca = enroll.HOST_CA_PUB.read_text() if enroll.HOST_CA_PUB.exists() else None
    admin.write_known_hosts(ca)
    argv = [*admin.exec_argv(tag), command]
    proc = subprocess.run(
        argv,
        env=admin.connect_env(),
        input=pin + "\n",  # gate reads the PIN as the first stdin line
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if proc.stdout:
        click.echo(proc.stdout, nl=False)
    if proc.stderr:
        click.echo(proc.stderr, nl=False, err=True)
    raise SystemExit(proc.returncode)


@admin_grp.command("rekey")
@click.argument("tag")
def admin_rekey(tag: str):
    """Re-pin a box's SSH host key after it was rebuilt/rotated (operator review)."""
    from sddc.remote import admin

    _load_creds()
    res = admin.pin_host_key(tag, rekey=True)
    click.echo(json.dumps(res, indent=2))


@admin_grp.command("deregister")
@click.argument("tag")
def admin_deregister(tag: str):
    """Delete a box's Cloudflare resources so its tag can re-onboard (wiped box)."""
    from sddc.cloudflare import get_cloudflare_client
    from sddc.remote import admin, enroll

    _load_creds()

    def _dns_del(name):
        cf = get_cloudflare_client()
        for rec in cf.list_dns_records(name=name) or []:
            rid = rec.get("id") if isinstance(rec, dict) else getattr(rec, "id", None)
            if rid:
                cf.delete_dns_record(rid)

    actions = enroll.deregister_box(_mgr(), tag, dns_delete=_dns_del)
    pins = admin._load_pins()
    if pins.pop(tag, None) is not None:
        admin._save_pins(pins)
        actions.append("local pin removed")
    click.echo(json.dumps({"tag": tag, "deregistered": actions}, indent=2))


@remote.command("bootstrap")
@click.option("--role", type=click.Choice(["admin", "support", "auto"]), default="auto")
@click.option("--team", default="sddcinfo", help="Zero Trust team (admin box WARP enrollment).")
def remote_bootstrap(role: str, team: str):
    """Idempotent lifeline reconcile for bootstrap.sh (role-gated, non-disruptive).

    Converges the remote-access path from ANY starting state: never registered,
    half-registered, registration revoked upstream, a session enabled before the
    box was registered, or a healthy live session (preserved untouched). The
    point is that "re-run bootstrap.sh" is the single recovery instruction a
    customer ever needs.
    """
    from sddc.remote import admin as admin_mod

    _load_creds()  # bootstrap runs without direnv; ensure CF creds are in the env
    resolved = _resolve_role(role)
    active = _session_active()
    registered = paths.is_enrolled()
    click.echo(f"role={resolved} active_session={active} registered={registered}")
    if resolved == "admin":
        # NOTE: bootstrap does NOT touch WARP. The GB10 is a travel-router; an
        # always-on full tunnel breaks the AP clients' internet. WARP is
        # operator-driven (`sddc gb10 warp zt enroll` once, then connect on demand
        # from the :4443 WARP card). Remote support does not need WARP.
        try:
            admin_mod.init(_mgr())
            click.echo("  admin init converged")
        except admin_mod.SingletonViolation as e:
            click.echo(click.style(f"  admin init skipped: {e}", fg="yellow"))
        return
    # Any non-admin box is a support box. It holds NO Cloudflare credential, so
    # everything below is local state + at most one HTTPS call to the public
    # onboarding service. All output here is customer-facing: plain language,
    # no operator-side instructions.
    _support_bootstrap(active=active, registered=registered)


def _session_active() -> bool:
    """Non-raising session probe (the ctl may not be installed yet)."""
    try:
        _rc, status_out = _ctl(["status"], capture=True)
    except click.ClickException:
        return False
    try:
        return bool(json.loads(status_out or "{}").get("active", False))
    except json.JSONDecodeError:
        return False


def _support_bootstrap(*, active: bool, registered: bool) -> None:
    """Support-box convergence (see remote_bootstrap). Never hard-fails."""
    if active and registered:
        # A support engineer may be connected right now. Re-assert the FULL stack
        # anyway: install_engine is exec'd per call, and _install_box_system is
        # non-disruptive (daemon-reload + enable/disable + idempotent useradd; it
        # never stops or restarts the live connector/sshd). units=False here was
        # the field defect (2026-06-13): a box re-bootstrapped while a session was
        # live kept current engine code but a STALE sudoers/units set forever, so
        # the support grant never landed. Re-asserting keeps the session intact
        # while healing any drift.
        _refresh_stack(units=True)
        click.echo("  support session active - preserved; support stack re-asserted (units + sudoers)")
        return
    if active and not registered:
        # Enabled before the device was registered: no tunnel exists, so this
        # session can never be reached. It only blocks healing - clear it.
        click.echo("  clearing an unusable support session (this device was not registered when it was enabled)")
        try:
            _ctl(["disable"])
        except click.ClickException:
            pass
    if registered and _registration_revoked():
        click.echo("  this device's registration was revoked; registering it again")
        _wipe_registration()
        registered = False
    if registered and _hostname_scheme_stale():
        # Registered under a retired hostname scheme (e.g. the 2-label
        # `<tag>.rs.sddc.info` from before the 1-label cutover, which has no
        # edge TLS cert). Re-onboard: the call carries the signed-recovery proof
        # and the Worker migrates this device's tunnel/DNS/app to the current
        # cert-covered hostname, keeping the same identity. No manual deregister.
        click.echo("  migrating this device to the current support hostname")
        if _self_onboard_via_worker():
            click.echo("  remote support is set up (stays OFF until enabled from the settings page)")
            return
        click.echo(click.style("  migration did not complete; re-run bootstrap.sh (check internet).", fg="yellow"))
        return
    if registered:
        _refresh_stack(units=True)
        click.echo("  remote support is set up (stays OFF until enabled from the settings page)")
        return
    if _half_onboarded():
        # A crash mid-onboard left identity material (host key / tunnel token)
        # without a complete enrollment. The onboard call below carries the
        # signed-recovery proof, so the same identity heals automatically.
        click.echo("  an earlier setup attempt did not finish; recovering this device's registration")
    if _self_onboard_via_worker():
        click.echo("  remote support is set up (stays OFF until enabled from the settings page)")
        return
    bundle = _find_pending_bundle()
    if bundle is not None:
        try:
            _box_setup_privileged(bundle)
            click.echo("  remote support is set up (stays OFF until enabled from the settings page)")
            return
        except Exception as e:
            click.echo(click.style(f"  the provided enrollment file could not be applied: {e}", fg="yellow"))
    click.echo(click.style("  remote support could not be set up (see the reason above).", fg="yellow"))
    click.echo("  Check this device's internet connection and re-run bootstrap.sh.")
    click.echo("  If it keeps failing, share the message above with your support contact.")


def _refresh_stack(*, units: bool) -> None:
    """Refresh the installed engine (and optionally re-assert the system units).

    Privilege-aware and never fatal: in-process when root, via the narrow sudo
    re-invoke otherwise, a warning when neither is possible.
    """
    from sddc.remote import connector

    if paths.TEST_MODE or os.geteuid() == 0:
        try:
            connector.install_engine()
            if units:
                _install_box_system(connector)
        except Exception as e:
            click.echo(click.style(f"  support stack refresh failed: {e}", fg="yellow"))
        return
    sddc_bin = shutil.which("sddc") or "sddc"
    argv = ["sudo", "-n", sddc_bin, "remote", "refresh-stack"]
    if units:
        argv.append("--units")
    if subprocess.run(argv, check=False, capture_output=True).returncode != 0:
        click.echo(
            click.style(
                "  support stack refresh skipped (needs administrator rights; re-run bootstrap.sh)", fg="yellow"
            )
        )


@remote.command("refresh-stack")
@click.option("--units", is_flag=True, help="Also re-assert the sshd/connector units + sudoers.")
def refresh_stack_cmd(units: bool):
    """Reinstall the support engine (and units) in place. Internal: the
    bootstrap path re-invokes this under sudo when not already root."""
    from sddc.remote import connector

    connector.install_engine()
    if units:
        _install_box_system(connector)
    click.echo("support stack refreshed")


def _registration_revoked() -> bool:
    """True ONLY when the onboarding service definitively reports this device's
    registration gone (released upstream). Network trouble means "assume still
    registered": never wipe local state on a guess."""
    import urllib.request

    tag = _box_tag()
    if not tag:
        return False
    url = os.environ.get("SDDC_ONBOARD_URL", ONBOARD_URL_DEFAULT)
    check = urllib.request.Request(  # noqa: S310 - fixed https host
        url.rsplit("/", 1)[0] + "/check?tag=" + tag,
        headers={"user-agent": ONBOARD_USER_AGENT},
    )
    try:
        with urllib.request.urlopen(check, timeout=10) as resp:  # noqa: S310
            payload = json.loads(resp.read().decode())
    except Exception:
        return False
    return payload.get("registered") is False


def _half_onboarded() -> bool:
    """True when a crashed earlier onboard left the identity-locking material
    (host key or tunnel token) without a complete enrollment."""
    try:
        return not paths.is_enrolled() and (paths.HOST_KEY.exists() or paths.TUNNEL_TOKEN_FILE.exists())
    except OSError:
        return False


def _wipe_registration() -> None:
    """Drop stale registration material but KEEP the SSH host key: the key is
    the device's identity and lets a re-registration keep the same pinned key.
    Unlink failures are benign (a re-registration overwrites in place)."""
    for p in (paths.TUNNEL_TOKEN_FILE, paths.ENROLL_META):
        try:
            p.unlink()
        except OSError:
            pass


def _find_pending_bundle() -> Path | None:
    """An enrollment bundle the admin dropped for this box to consume (no CF call
    from the box). Checked in a couple of conventional spots."""
    for cand in (paths.PENDING_BUNDLE, Path.home() / "sddc-remote-bundle.json"):
        try:
            if cand.exists():
                return cand
        except OSError:
            continue
    return None


def _safe_service_tag() -> str | None:
    try:
        from sddc.tools.appliance_identity import service_tag_or_raise

        return service_tag_or_raise()
    except Exception:
        return None


def _hostname_scheme_stale() -> bool:
    """True when the recorded enrollment hostname does not match what the current
    `target_hostname` produces, i.e. the box enrolled under a retired scheme (the
    2-label `<tag>.rs.sddc.info`, which has no edge cert). Such a box must
    re-onboard so the Worker migrates it to the current cert-covered hostname."""
    from sddc.remote import enroll

    tag = _box_tag()
    if not tag:
        return False
    try:
        current = (json.loads(paths.ENROLL_META.read_text()).get("hostname") or "").strip().lower()
    except OSError, json.JSONDecodeError:
        return False
    return bool(current) and current != enroll.target_hostname(tag)


def _box_tag() -> str | None:
    """The device identity used for tunnel/hostname naming, in priority order:

    1. an existing registration's hostname prefix (so the identity NEVER drifts
       once registered, even if DMI becomes readable later),
    2. the Dell service tag,
    3. a machine-id derived tag (``mid<12hex>``) - some units ship placeholder
       or unreadable DMI serials and registration must not silently skip then.
    """
    try:
        from sddc.remote import enroll

        meta = json.loads(paths.ENROLL_META.read_text())
        host = (meta.get("hostname") or "").strip().lower()
        if host:
            # The hostname is `<tag>-rs.sddc.info`; strip the suffix to recover
            # the bare tag (splitting on "." would keep the "-rs" and re-derive
            # `<tag>-rs-rs.sddc.info` on the next onboard).
            if host.endswith(enroll.RS_SUFFIX):
                return host[: -len(enroll.RS_SUFFIX)]
            return host.split(".", 1)[0]
    except OSError, json.JSONDecodeError:
        pass
    tag = _safe_service_tag()
    if tag:
        return tag.lower()
    try:
        mid = Path("/etc/machine-id").read_text().strip().lower()
        if len(mid) >= 12 and all(c in "0123456789abcdef" for c in mid):
            return f"mid{mid[:12]}"
    except OSError:
        pass
    return None


# Public, stable onboarding endpoint (no secret). Overridable for testing only;
# production relies on this baked constant since the hostname is mandatory.
ONBOARD_URL_DEFAULT = "https://onboard.sddc.info/onboard"

# Context string for the signed-recovery proof; must match the Worker verbatim.
RECOVERY_CONTEXT = "sddc-onboard-recover"

# Cloudflare's bot protection 403s the default `Python-urllib/x.y` user agent
# before the Worker ever sees the request (live-confirmed 2026-06-12), so every
# box-side call to the onboarding service must carry a product UA.
ONBOARD_USER_AGENT = "sddc-remote-onboard/1.0"


def _self_onboard_via_worker() -> bool:
    """Register this box with the onboarding service. Returns True on success.

    Runs privileged (in-process as root, else one sudo re-invoke) so the SSH
    host key persists at its durable /etc/ssh/rs home BEFORE the network call:
    a failed attempt then retries with the SAME identity, which is what makes
    the Worker's signed-recovery path work. NO Cloudflare credential is ever on
    the box: just one HTTPS POST. Every failure prints WHY (customer-facing).
    """
    if paths.TEST_MODE or os.geteuid() == 0:
        return _onboard_box() == 0
    sddc_bin = shutil.which("sddc") or "sddc"
    rc = subprocess.run(["sudo", "-n", sddc_bin, "remote", "onboard-box"], check=False).returncode
    return rc == 0


@remote.command("onboard-box")
def onboard_box_cmd():
    """Self-register this device with the onboarding service. Internal: the
    bootstrap path re-invokes this under sudo when not already root."""
    raise SystemExit(_onboard_box())


# Waits between onboarding POST attempts: try, then retry after 2 s, then 5 s.
ONBOARD_RETRY_WAITS_S = (2, 5)


def _post_onboard(url: str, request_body: dict[str, Any]) -> dict[str, Any] | None:
    """POST to the onboarding service with bounded retries.

    Network trouble (timeout, DNS, refused connection) and HTTP 5xx are
    transient: up to three attempts with 0/2/5 second waits, each retry echoed
    in customer language. Any 4xx is a definitive answer and is never retried.
    Returns the decoded payload, or None after printing why it failed. The
    product user-agent is mandatory: Cloudflare's bot protection 403s the
    default Python-urllib UA before the Worker ever sees the request.
    """
    import urllib.error
    import urllib.request

    attempts = len(ONBOARD_RETRY_WAITS_S) + 1
    last_problem = "no answer"
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(  # noqa: S310 - fixed https onboarding URL
            url,
            data=json.dumps(request_body).encode(),
            headers={"content-type": "application/json", "user-agent": ONBOARD_USER_AGENT},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 409:
                click.echo(
                    click.style(
                        "  this device's identity is already registered to a different installation; "
                        "ask your support contact to release it, then re-run bootstrap.sh",
                        fg="yellow",
                    )
                )
                return None
            if e.code < 500:
                # A definitive refusal: retrying cannot change the answer.
                click.echo(click.style(f"  the registration service reported an error (HTTP {e.code})", fg="yellow"))
                return None
            last_problem = f"HTTP {e.code}"
        except Exception as e:
            last_problem = str(e)[:120]
        if attempt < attempts:
            wait = ONBOARD_RETRY_WAITS_S[attempt - 1]
            click.echo(
                f"  the registration service did not answer (attempt {attempt} of {attempts}); "
                f"trying again in {wait} seconds..."
            )
            time.sleep(wait)
    click.echo(
        click.style(
            f"  the registration service is unreachable ({last_problem}) after {attempts} attempts", fg="yellow"
        )
    )
    return None


def _onboard_box() -> int:
    """The privileged self-registration body. 0 on success, 1 on any failure."""
    from sddc.remote import bundle as bundle_mod
    from sddc.remote import connector

    url = os.environ.get("SDDC_ONBOARD_URL", ONBOARD_URL_DEFAULT)
    tag = _box_tag()
    if not tag:
        click.echo(
            click.style("  no usable device identity (service tag and machine-id are both unreadable)", fg="yellow")
        )
        return 1
    host_key, host_pub = _ensure_host_identity(tag)
    if not host_key:
        return 1
    request_body: dict[str, Any] = {"service_tag": tag, "host_pubkey": host_pub}
    recover = _sign_recovery(tag)
    if recover:
        # Harmless on first registration; on a re-run after a half-failure or a
        # lost token, this proof lets the service reissue this device's bundle.
        request_body["recover"] = recover
    payload = _post_onboard(url, request_body)
    if payload is None:
        return 1
    if not payload.get("ok"):
        click.echo(click.style(f"  registration was refused: {payload.get('error')}", fg="yellow"))
        return 1
    bundle_json = bundle_mod.seal_bundle(
        {
            "tunnel_token": payload["tunnel_token"],
            "admin_pubkey": payload["admin_pubkey"],
            "host_key": host_key,  # self-generated; no CA cert (the admin pins it)
            "hostname": payload["hostname"],
            "tunnel_id": payload["tunnel_id"],
        }
    )
    bundle_mod.consume_bundle(bundle_json)
    connector.install_engine()
    _install_box_system(connector)
    if payload.get("recovered"):
        click.echo("  recovered this device's existing registration")
    return 0


def _ensure_host_identity(tag: str) -> tuple[str | None, str]:
    """The box's SSH host key, persisted at its durable home BEFORE any network
    call. Reuses an existing key (the device identity); generates one if absent.
    Returns (private_key_text, public_key_text), (None, "") on failure."""
    from sddc.remote import bundle as bundle_mod

    paths.ensure_dirs()
    if not paths.HOST_KEY.exists():
        gen = subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-f", str(paths.HOST_KEY), "-N", "", "-C", f"sddc-remote-{tag}"],
            capture_output=True,
            text=True,
        )
        if gen.returncode != 0:
            click.echo(click.style(f"  host-key generation failed: {gen.stderr[:160]}", fg="yellow"))
            return None, ""
        os.chmod(paths.HOST_KEY, 0o600)
    pub_path = Path(str(paths.HOST_KEY) + ".pub")
    if not pub_path.exists():
        regen = subprocess.run(["ssh-keygen", "-y", "-f", str(paths.HOST_KEY)], capture_output=True, text=True)
        if regen.returncode != 0:
            click.echo(click.style("  the stored host key is unreadable; cannot derive its public half", fg="yellow"))
            return None, ""
        pub_path.write_text(regen.stdout)
    return bundle_mod.read_secret(paths.HOST_KEY), pub_path.read_text().strip()


def _sign_recovery(tag: str) -> dict[str, Any] | None:
    """Proof-of-possession of the persisted host key (Ed25519 over
    ``<context>|<tag>|<ts>``). The Worker only honors a re-registration when
    this verifies against the host key it recorded at first onboard, so a lost
    tunnel token heals on re-run while a stranger guessing tags is refused.
    Returns None when no proof is possible (fresh registration still works)."""
    try:
        from cryptography.hazmat.primitives.serialization import load_ssh_private_key
    except ImportError:
        return None
    from sddc.remote import bundle as bundle_mod

    bundle_mod.guard_secret_perms(paths.HOST_KEY)
    try:
        key = load_ssh_private_key(paths.HOST_KEY.read_bytes(), password=None)
        ts = int(time.time())
        sig = key.sign(f"{RECOVERY_CONTEXT}|{tag}|{ts}".encode())
    except Exception:
        return None
    return {"ts": ts, "sig": base64.b64encode(sig).decode()}


def _box_setup_privileged(bundle_path: Path) -> None:
    """Lay the bundle down with the privilege box-setup needs (writes /etc + the
    rsupport user + systemd units). In-process when already root/TEST; otherwise
    re-invoke `sddc remote box-setup` under sudo (CF enroll ran as the operator,
    who holds the age-store creds; the install needs root)."""
    from sddc.remote import bundle as bundle_mod
    from sddc.remote import connector

    if paths.TEST_MODE or os.geteuid() == 0:
        bundle_mod.consume_bundle(bundle_path.read_text())
        connector.install_engine()
        _install_box_system(connector)
        return
    sddc_bin = shutil.which("sddc") or "sddc"
    rc = subprocess.run(["sudo", "-n", sddc_bin, "remote", "box-setup", str(bundle_path)], check=False).returncode
    if rc != 0:
        raise click.ClickException(
            f"box-setup needs root (sudo failed). Run manually: sudo sddc remote box-setup {bundle_path}"
        )


def _resolve_role(role: str) -> str:
    if role != "auto":
        return role
    from sddc.remote import admin as admin_mod

    if (admin_mod.ADMIN_DIR / "role").exists():
        return (admin_mod.ADMIN_DIR / "role").read_text().strip()
    if paths.ROLE_FILE.exists():
        return paths.ROLE_FILE.read_text().strip()
    return "none"


@remote.command("enroll")
@click.argument("tag")
@click.option("--out", "-o", type=click.Path(), default=None, help="Write the bundle JSON here.")
def remote_enroll(tag: str, out: str | None):
    """Provision a box's Cloudflare resources and emit its enrollment bundle."""
    from sddc import creds
    from sddc.cloudflare import get_cloudflare_client
    from sddc.remote import admin as admin_mod
    from sddc.remote import enroll

    mgr = _mgr()
    admin_pubkey = admin_mod.ensure_admin_key()  # the key the box will authorize
    # Shared connect service token (created once, stored for cloudflared access ssh).
    token_id, new_creds = enroll.ensure_connect_token(mgr)
    if new_creds:
        creds.set_credentials(new_creds)
        click.echo("  connect service token created + stored (CF_ACCESS_CLIENT_ID/SECRET)")

    # DNS CNAME (Access-gated) via the legacy zone client.
    def _dns(name, content):
        cf = get_cloudflare_client()
        existing = cf.list_dns_records(name=name)
        if existing:
            cf.update_dns_record(existing[0]["id"], content=content, proxied=True)
        else:
            cf.create_dns_record(type="CNAME", name=name, content=content, proxied=True)

    with tempfile.TemporaryDirectory() as td:
        result = enroll.enroll_box(
            tag,
            mgr,
            connect_token_id=token_id,
            admin_pubkey=admin_pubkey,
            workdir=Path(td),
            dns_create=_dns,
        )
        bundle_json = enroll.emit_bundle_json(result)
    for a in result.actions:
        click.echo(f"  {a}")
    if out:
        Path(out).write_text(bundle_json)
        os.chmod(out, 0o600)
        click.echo(f"bundle -> {out} (contains the box host key; transfer securely)")
    else:
        click.echo(bundle_json)


# The onboard-worker subgroup lives in remote_onboard_worker.py (1000-line
# ceiling); attach it here so `sddc remote onboard-worker ...` is unchanged.
remote.add_command(onboard_worker_grp)
