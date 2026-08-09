"""``sddc gb10 admin`` - lifecycle for the GB10 admin web console.

The console is a host ``systemctl --user`` service on :4443 (gated web control
plane). This group installs / controls that unit and manages the console
credential. It is deliberately NOT an ``@operator_command`` re-exec: it installs
into the invoking operator's user manager and runs in place. On a box that has
the appliance operator account, the lifecycle verbs (install/up/restart/
watchdog) therefore REFUSE under any other user (see
``_require_operator_context``): one port, one manager, one console.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import click

from sddc.admin_console import cf_env
from sddc.commands.gb10 import gb10
from sddc.tools import systemd_user

_UNIT = "sddc-gb10-admin.service"
_WATCHDOG = "sddc-gb10-admin-watchdog"

# The appliance operator. On a box that HAS this account, its user manager runs
# the one true console; any other user's copy is a duplicate that fights for
# :4443 (single port, two managers).
_OPERATOR = "delladmin"


def _operator_exists() -> bool:
    import pwd

    try:
        pwd.getpwnam(_OPERATOR)
    except KeyError:
        return False
    return True


def _invoking_user() -> str:
    """pwd-based resolution, never $USER/$HOME (sudo and units lie in env)."""
    import os
    import pwd

    return pwd.getpwuid(os.getuid()).pw_name


def _require_operator_context(verb: str) -> None:
    """Refuse lifecycle verbs under any user but the operator, on boxes that
    HAVE the operator; runs BEFORE any side effect.

    On 2026-07-10 a suite step invoked `admin install` as a non-operator user
    and minted a duplicate console that crash-looped every 3s against the
    operator's :4443 (and would race it at boot). install/up/restart/watchdog
    are guarded; down/uninstall/status/logs stay open so cleanup of exactly
    such a duplicate is never blocked. Dev boxes without the operator account
    keep current-user behavior.
    """
    if not _operator_exists():
        return
    user = _invoking_user()
    if user == _OPERATOR:
        return
    click.secho(
        f"refused: `sddc gb10 admin {verb}` as user '{user}'. This box has the "
        f"appliance operator '{_OPERATOR}', whose console owns :4443; a "
        f"second per-user install would fight it for the port. Run in the "
        f"operator context, or use `sddc gb10 dev deploy --only sddc-cli` "
        f"(which restarts the operator's console).",
        fg="red",
    )
    sys.exit(1)


# nv-monitor is the box-wide host metrics exporter (GPU via NVML, unified memory,
# big.LITTLE CPU) that every project's console scrapes on :9100. Unlike the
# console (a `systemctl --user` service) it is a SYSTEM unit: it must run in every
# mode from one consistent source, independent of who is logged in, so it lives in
# /etc/systemd/system and is enabled with plain `systemctl` (not `--user`).
_NVMON_UNIT = "nv-monitor.service"
_NVMON_UNIT_PATH = Path("/etc/systemd/system") / _NVMON_UNIT
_NVMON_BIN = Path("/usr/local/bin/nv-monitor")
_NVMON_PORT = 9100


def _render_unit() -> str:
    sddc_bin = systemd_user.sddc_bin()
    path = systemd_user.default_path_env()
    home = str(Path.home())
    # EnvironmentFile=- : the leading `-` makes a missing file non-fatal. It
    # carries the Cloudflare creds the console needs to list enrolled devices
    # (written by `cf_env.reconcile` on the admin box only).
    return (
        "[Unit]\n"
        "Description=GB10 Admin console (gated web control plane on :4443)\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        # No start-rate limit: a fast-crash loop (e.g. the 2026-07-10 unreadable
        # shared TLS key) tripped the default burst limit and left :4443 DOWN
        # until a human ran reset-failed. The console is the box's control
        # plane; retrying a tiny process every few seconds forever is cheaper
        # than a dead panel.
        "StartLimitIntervalSec=0\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"Environment=HOME={home}\n"
        f'Environment="PATH={path}"\n'
        f"EnvironmentFile=-{cf_env.env_file()}\n"
        f"ExecStart={sddc_bin} gb10 admin _serve\n"
        # always (not on-failure): recover from any exit, so :4443 is priority-1
        # to come back up. A wedged-but-alive process is caught by the watchdog.
        "Restart=always\n"
        "RestartSec=3\n"
        # Bound start so a slow first boot does not look hung; the listener binds
        # in seconds once the cert resolves (load shared, else fast fallback).
        "TimeoutStartSec=30\n"
        # Bound stop and SIGKILL the whole cgroup if the graceful window lapses.
        # uvicorn itself caps the graceful drain at 10s (timeout_graceful_shutdown
        # in serve.py); TimeoutStopSec=15 is the systemd backstop, and
        # KillMode=mixed sends SIGTERM to the main pid then SIGKILL to any
        # survivors, so an open SSE / `journalctl -f` stream can never wedge a
        # restart for minutes (the boot-time failure this fixes).
        "TimeoutStopSec=15\n"
        "KillMode=mixed\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _render_watchdog_service() -> str:
    sddc_bin = systemd_user.sddc_bin()
    path = systemd_user.default_path_env()
    home = str(Path.home())
    return (
        "[Unit]\n"
        "Description=GB10 admin console watchdog (restart :4443 if wedged)\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"Environment=HOME={home}\n"
        f'Environment="PATH={path}"\n'
        f"ExecStart={sddc_bin} gb10 admin watchdog\n"
    )


def _render_watchdog_timer() -> str:
    return (
        "[Unit]\n"
        "Description=Run the GB10 admin console watchdog periodically\n\n"
        "[Timer]\n"
        "OnBootSec=120\n"
        "OnUnitActiveSec=60\n"
        "AccuracySec=15\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def _render_nvmon_unit() -> str:
    # A plain always-on system service: no watchdog and no boot-grace dance (a
    # stateless exporter, so Restart=always fully covers recovery). WantedBy
    # multi-user.target brings it up on every boot in every mode.
    return (
        "[Unit]\n"
        "Description=Box-wide host metrics exporter (GPU via NVML, unified memory, "
        "big.LITTLE CPU) scraped by every project console on :9100\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={_NVMON_BIN} -n -p {_NVMON_PORT}\n"
        "Restart=always\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def _sudo(*args: str, stdin: str | None = None) -> tuple[int, str]:
    """Run ``sudo <args>``; return (rc, combined output). The exporter is a SYSTEM
    unit, so staging its binary and writing/enabling the unit need root; status
    reads do not (see ``_nvmon_active_state``)."""
    p = subprocess.run(["sudo", *args], input=stdin, capture_output=True, text=True, check=False)
    return p.returncode, (p.stdout + p.stderr).strip()


def _nvmon_src() -> Path:
    """The repo-known nv-monitor build location on the operator's box.

    A function (not a constant) so it resolves HOME at call time and is trivially
    mockable in tests. Install stages this binary to /usr/local/bin when present.
    """
    return Path.home() / "tools" / "nv-monitor" / "nv-monitor"


def _same_binary(a: Path, b: Path) -> bool:
    """True if two files are byte-identical (size, then SHA-256). Guards the sudo
    copy so a re-install never rewrites an unchanged binary."""
    import hashlib

    def _digest(p: Path) -> str:
        h = hashlib.sha256()
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    try:
        if a.stat().st_size != b.stat().st_size:
            return False
        return _digest(a) == _digest(b)
    except OSError:
        return False


def _stage_nvmon_binary(quiet: bool) -> bool:
    """Stage the nv-monitor binary to /usr/local/bin if a source build exists.

    Returns True when a usable binary is present at the target afterwards (the
    caller should then install the unit), False to skip cleanly. Copies only when
    the source exists AND the target is absent or differs by checksum, so a
    re-install is a no-op on an unchanged binary. When both source and target are
    absent it is a soft skip (not every box has the exporter built), never a fail.
    """
    src = _nvmon_src()
    target = _NVMON_BIN
    if not src.exists():
        if target.exists():
            return True  # no source to refresh from, but a prior install left it
        click.secho("nv-monitor binary not found; host metrics exporter not installed", fg="yellow")
        return False
    if target.exists() and _same_binary(src, target):
        if not quiet:
            click.secho(f"[OK] nv-monitor already current at {target}", fg="green")
        return True
    rc, out = _sudo("install", "-m", "0755", str(src), str(target))
    if rc != 0:
        click.secho(f"[WARN] staging nv-monitor to {target} failed: {out[:200]}", fg="yellow")
        return target.exists()  # an older copy still lets us manage the unit
    if not quiet:
        click.secho(f"[OK] staged nv-monitor -> {target}", fg="green")
    return True


def _install_nvmon_unit(quiet: bool, no_enable: bool, no_start: bool) -> None:
    """Stage the exporter and install the always-on nv-monitor SYSTEM unit.

    Non-fatal throughout: a missing binary or a sudo failure warns and returns so
    it can never break the console install (the exporter is optional per box).
    """
    if not _stage_nvmon_binary(quiet):
        return
    rc, out = _sudo("tee", str(_NVMON_UNIT_PATH), stdin=_render_nvmon_unit())
    if rc != 0:
        click.secho(f"[WARN] writing {_NVMON_UNIT_PATH} failed: {out[:200]}", fg="yellow")
        return
    _sudo("systemctl", "daemon-reload")
    if no_enable:
        click.secho(f"nv-monitor staged; enable later: sudo systemctl enable --now {_NVMON_UNIT}", fg="cyan")
        return
    args = ["enable"] if no_start else ["enable", "--now"]
    rc, out = _sudo("systemctl", *args, _NVMON_UNIT)
    if rc != 0:
        click.secho(f"[WARN] enabling {_NVMON_UNIT} failed: {out[:200]}", fg="yellow")
        return
    if not quiet:
        state = "enabled" if no_start else "enabled + started"
        click.secho(f"[OK] {_NVMON_UNIT} {state} (host metrics on :9100)", fg="green")


def _nvmon_active_state() -> str:
    """``systemctl is-active nv-monitor.service`` (a SYSTEM unit; reads need no
    sudo). Returns the raw state (active / inactive / failed) or 'unknown'."""
    try:
        p = subprocess.run(
            ["systemctl", "is-active", _NVMON_UNIT],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return "unknown"
    return p.stdout.strip() or p.stderr.strip() or "unknown"


@gb10.group("admin")
def admin() -> None:
    """Admin web console on :4443 (host-aware control plane).

    Reachable as both ``sddc gb10 admin`` and the host-neutral ``sddc admin``.
    On a non-gb10 host the console degrades to its host-neutral cards: the
    host_gate middleware refuses appliance-only routes (radio, provision,
    firmware, GPU-mode, WARP/WAN, self-update, remote) with 403 and the
    frontend hides those cards."""


@admin.command("install")
@click.option("--no-enable", is_flag=True, help="Write the unit but do not enable/start it.")
@click.option("--no-start", is_flag=True, help="Enable for boot but skip starting now.")
@click.option("-q", "--quiet", is_flag=True, help="Reduce output to errors only.")
def install(no_enable: bool, no_start: bool, quiet: bool) -> None:
    """Install the admin-console user unit; ensure the secret + TLS certs."""
    _require_operator_context("install")
    if shutil.which("systemctl") is None:
        click.secho("systemctl not found - this OS does not use systemd.", fg="red")
        sys.exit(1)

    from sddc.admin_console import auth, tls

    auth.load_or_create_secret()
    try:
        tls.ensure_certs()
    except RuntimeError as exc:
        click.secho(f"[WARN] TLS cert generation: {exc}", fg="yellow")

    # Linger + user bus BEFORE the first `systemctl --user` call: on a headless
    # first boot the user manager / XDG_RUNTIME_DIR may not exist yet, so a
    # daemon-reload would fail before lingering is even set. Enable linger (which
    # makes logind create /run/user/<uid>), point the bus at it, and verify.
    if not no_enable:
        systemd_user.enable_linger()
        systemd_user.ensure_user_bus()
        if not systemd_user.linger_enabled():
            click.secho(
                "[WARN] linger is NOT enabled; the console may not start at boot. "
                "Fix with: sudo loginctl enable-linger $USER",
                fg="yellow",
            )

    path = systemd_user.write_unit(_UNIT, _render_unit())
    systemd_user.write_unit(f"{_WATCHDOG}.service", _render_watchdog_service())
    systemd_user.write_unit(f"{_WATCHDOG}.timer", _render_watchdog_timer())
    if not quiet:
        click.secho(f"[OK] wrote {path}", fg="green")
    rc, _out, err = systemd_user.daemon_reload()
    if rc != 0:
        click.secho(f"daemon-reload failed: {err}", fg="red")
        sys.exit(rc or 1)

    # Console Cloudflare creds for device-management listing. No-op (and removes
    # any stale file) off the admin box; reconcile try-restarts if already running.
    try:
        res = cf_env.reconcile(restart=True)
        if res.get("written"):
            click.secho(f"[OK] console Cloudflare creds ({res['auth']}) -> {res['path']}", fg="green")
        elif res.get("reason") == "incomplete_creds":
            click.secho(
                "[WARN] admin box but Cloudflare creds incomplete; device list will show a diagnostic.", fg="yellow"
            )
    except Exception as exc:
        click.secho(f"[WARN] console Cloudflare cred reconcile: {exc}", fg="yellow")

    # nv-monitor: the always-on box-wide host metrics exporter on :9100, a SYSTEM
    # unit every project console scrapes. Soft-skips when the binary is absent, so
    # it never blocks the console install.
    _install_nvmon_unit(quiet, no_enable, no_start)

    if no_enable:
        click.secho(f"Skipping enable/start. Activate later: systemctl --user enable --now {_UNIT}", fg="cyan")
        return
    rc, _out, err = systemd_user.systemctl("enable", _UNIT) if no_start else systemd_user.enable_now(_UNIT)
    if rc != 0:
        click.secho(f"enable failed: {err}", fg="red")
        sys.exit(rc or 1)
    # Watchdog timer: catches a wedged process that Restart=always cannot (it
    # exits 0 / still holds the port).
    systemd_user.systemctl("enable", f"{_WATCHDOG}.timer") if no_start else systemd_user.enable_now(
        f"{_WATCHDOG}.timer"
    )
    click.secho(f"[OK] {_UNIT} {'enabled' if no_start else 'enabled + started'}", fg="green")
    if not quiet:
        click.echo(
            "  URL:    https://10.42.0.1:4443\n"
            "  Secret: sddc gb10 admin password show\n"
            "  Logs:   journalctl --user -u sddc-gb10-admin.service -f"
        )


@admin.command("uninstall")
@click.option("-q", "--quiet", is_flag=True)
def uninstall(quiet: bool) -> None:
    """Stop, disable, and remove the console unit (secret + certs preserved)."""
    systemd_user.disable_now(f"{_WATCHDOG}.timer")
    systemd_user.disable_now(_UNIT)
    for name in (_UNIT, f"{_WATCHDOG}.timer", f"{_WATCHDOG}.service"):
        path = systemd_user.user_unit_dir() / name
        if path.exists():
            path.unlink()
            if not quiet:
                click.secho(f"[OK] removed {path}", fg="green")
    systemd_user.daemon_reload()


# A busy-but-alive console must never be killed, so the watchdog only restarts
# after this many CONSECUTIVE unreachable probes (with the socket also confirmed
# down), spaced one timer tick apart. Three ~60s ticks ~= a 3 min real outage
# before any restart, well past a transient stall.
_WATCHDOG_FAIL_THRESHOLD = 3
# Skip the unreachable check entirely while the unit is still inside its boot
# grace: a cold start loads/mints the cert and binds the listener, and probing
# during that window false-positives "wedged" and restarts a healthy boot.
_WATCHDOG_BOOT_GRACE_S = 90
_ADMIN_PORT = 4443


def _fail_counter_path() -> Path:
    from sddc.admin_console.auth import console_dir

    return console_dir() / "watchdog-fails"


def _read_fail_count() -> int:
    try:
        return int(_fail_counter_path().read_text(encoding="utf-8").strip() or "0")
    except OSError, ValueError:
        return 0


def _write_fail_count(n: int) -> None:
    path = _fail_counter_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(str(n), encoding="utf-8")
    except OSError:
        pass  # the counter is best-effort; a missing file just resets to 0


def _socket_listening(port: int) -> bool:
    """True if something is accepting TCP on loopback:port. A wedged process can
    still hold the socket, so this is necessary-not-sufficient; the watchdog pairs
    it with the /healthz probe to tell 'busy but alive' from 'truly down'."""
    import socket as _socket

    with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        try:
            return s.connect_ex(("127.0.0.1", port)) == 0
        except OSError:
            return False


def _within_boot_grace() -> bool:
    """True while the unit is still inside its boot grace (recently (re)started),
    so the watchdog leaves a cold start alone."""
    import time

    props = systemd_user.show(_UNIT, "ActiveEnterTimestampMonotonic")
    raw = props.get("ActiveEnterTimestampMonotonic", "")
    try:
        active_us = int(raw)
    except TypeError, ValueError:
        return False
    if active_us <= 0:
        return False  # never reached active (or unknown): do not suppress
    now_us = time.clock_gettime(time.CLOCK_MONOTONIC) * 1_000_000
    return (now_us - active_us) < (_WATCHDOG_BOOT_GRACE_S * 1_000_000)


def _maybe_adopt_shared_cert() -> bool:
    """If the shared meeting-scribe leaf is valid but the console is serving a
    DIFFERENT leaf on the socket, restart once to adopt it (uvicorn has no
    in-process TLS hot-swap). Returns True if a restart was issued.

    The comparison is against the cert actually presented on :4443, NOT the
    on-disk fallback file. Fingerprinting the fallback file made the watchdog
    restart every cycle forever: once ensure_certs adopted the shared leaf the
    console already served it, but a leftover fallback file still read as a
    mismatch, so :4443 flapped ~every 70s. Comparing the live served leaf makes a
    stale on-disk file structurally incapable of causing a restart loop.
    """
    from sddc.admin_console import tls

    if not tls.shared_cert_available():
        return False
    shared_cert, _ = tls.shared_cert_paths()
    shared_fp = tls.cert_fingerprint(shared_cert)
    served_fp = tls.served_cert_fingerprint()
    # Fail safe: if the shared leaf is unreadable or we cannot probe what is being
    # served, do nothing. A missed adoption is far cheaper than a flapping console.
    if shared_fp is None or served_fp is None or served_fp == shared_fp:
        return False
    click.secho("watchdog: shared meeting-scribe cert available -> restarting :4443 to adopt it", fg="cyan")
    systemd_user.restart(_UNIT)
    return True


@admin.command("watchdog")
def watchdog() -> None:
    """Restart the console only when :4443 is genuinely wedged or down.

    Run by the watchdog timer. `Restart=always` recovers a crash/exit, but not a
    wedged process that still holds the port and answers TCP but not HTTP. This
    tolerates a busy-but-alive console: it restarts only after N consecutive
    unreachable probes with the socket also down, and it leaves a cold start
    alone during its boot grace. When meeting-scribe's shared cert appears it
    triggers one restart to adopt it (steady state: one cert on :443 and :4443).
    """
    _require_operator_context("watchdog")
    if not systemd_user.is_active(_UNIT):
        _write_fail_count(0)
        return  # not meant to be running; nothing to do

    # Adopt the shared cert (one restart) before health accounting; the restart
    # is the corrective action this tick.
    if _maybe_adopt_shared_cert():
        _write_fail_count(0)
        return

    if _within_boot_grace():
        return  # a cold start is binding the listener; do not probe-and-kill it

    reachable = _probe_surface(f"https://127.0.0.1:{_ADMIN_PORT}/healthz") == "gb10-admin"
    if reachable:
        _write_fail_count(0)
        return  # healthy

    # Unreachable. A listening socket means 'busy but alive' (do not count it as
    # a hard failure yet); only a down socket plus an unreachable probe is a true
    # outage. Either way, require N consecutive ticks before restarting.
    fails = _read_fail_count() + 1
    _write_fail_count(fails)
    listening = _socket_listening(_ADMIN_PORT)
    if fails < _WATCHDOG_FAIL_THRESHOLD:
        click.secho(
            f"watchdog: :4443 probe failed ({fails}/{_WATCHDOG_FAIL_THRESHOLD}, "
            f"socket {'up' if listening else 'down'}); waiting",
            fg="yellow",
        )
        return
    click.secho(
        f"watchdog: :4443 unreachable for {fails} consecutive ticks -> restarting",
        fg="yellow",
    )
    systemd_user.restart(_UNIT)
    _write_fail_count(0)


def _control(verb: str) -> None:
    rc, _out, err = systemd_user.systemctl(verb, _UNIT)
    if rc != 0:
        click.secho(f"systemctl --user {verb} {_UNIT} failed: {err}", fg="red")
        sys.exit(rc or 1)
    click.secho(f"[OK] admin console {verb}", fg="green")


@admin.command("up")
def up() -> None:
    """Start the admin console."""
    _require_operator_context("up")
    _control("start")


@admin.command("down")
def down() -> None:
    """Stop the admin console."""
    _control("stop")


@admin.command("restart")
def restart() -> None:
    """Restart the admin console."""
    _require_operator_context("restart")
    _control("restart")


@admin.command("status")
def status() -> None:
    """Show the admin-console unit status, plus the nv-monitor exporter state."""
    rc, out, err = systemd_user.status(_UNIT)
    click.echo(out or err)
    # The host metrics exporter is a separate SYSTEM unit, so its state is a
    # one-line read here, not part of the --user status above.
    click.echo(f"nv-monitor.service (host metrics :9100): {_nvmon_active_state()}")
    sys.exit(0 if rc in (0, 3) else rc)


@admin.command("verify")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable result.")
def verify(as_json: bool) -> None:
    """Assert :4443 is up and owned by this console.

    :4443 is the mode-independent admin entry point: it MUST answer in EVERY GB10
    mode (coder / dedicated / imagegen / splat), unlike :443 (the active mode's
    UI) or :80 (the captive of whichever subsystem owns the radio). This is the
    testable form of that invariant; ``gb10 status`` and health checks call it.
    """
    import json as _json

    surface = _probe_surface("https://127.0.0.1:4443/healthz")
    ok = surface == "gb10-admin"
    if as_json:
        click.echo(_json.dumps({"ok": ok, "surface": surface}))
    else:
        click.secho(
            f"  [{'OK ' if ok else 'XX '}] :4443 /healthz surface = {surface or '(unreachable)'}",
            fg="green" if ok else "red",
        )
        click.secho(
            "admin console verified (:4443 always-available)" if ok else "admin console NOT reachable on :4443",
            fg="green" if ok else "red",
        )
    sys.exit(0 if ok else 1)


@admin.command("logs")
@click.option("-f", "--follow", is_flag=True, help="Follow the journal.")
@click.option("-n", "--lines", default=200, help="Recent lines.")
def logs(follow: bool, lines: int) -> None:
    """Tail the admin-console journal."""
    cmd = ["journalctl", "--user", "-u", _UNIT, "-n", str(lines)]
    if follow:
        cmd.append("-f")
    subprocess.run(cmd, check=False)


@admin.command("password")
@click.argument("action", type=click.Choice(["show", "rotate"]), default="show")
def password(action: str) -> None:
    """Show the console login password, or rotate the break-glass secret.

    The console login is the unified appliance password ``DellMeetingAdmin<pin>``
    (same as SSH). ``rotate`` only rotates the hidden break-glass secret, not the
    appliance password (which is fixed by the Service Tag).
    """
    from sddc.admin_console import auth, network_admin

    if action == "rotate":
        # Rotating the signing key re-keys the cookie HMAC, so every live cookie
        # is invalidated at once (no server-side session store to clear).
        secret = auth.rotate_secret()
        # Web sessions are gone, so drop every network-admin grant too; otherwise
        # an IP could keep NAT + SSH after its cookie died.
        network_admin.revoke_all()
        click.secho("break-glass secret rotated; existing sessions + network admin revoked:", fg="yellow", err=True)
        click.echo(secret)
        return
    appw = auth.appliance_password()
    if appw is not None:
        click.echo(appw)
        click.secho("(the appliance password, same as SSH; this is the console login)", fg="cyan", err=True)
    else:
        click.secho("Service Tag unreadable; use the break-glass secret:", fg="yellow", err=True)
        click.echo(auth.load_or_create_secret())


def _probe_surface(url: str) -> str | None:
    """Return a /healthz endpoint's ``surface`` field, or None if unreachable."""
    import json

    try:
        p = subprocess.run(
            ["curl", "-sk", "--max-time", "4", url],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if p.returncode != 0 or not p.stdout:
        return None
    try:
        return json.loads(p.stdout).get("surface")
    except ValueError, AttributeError:
        return None


@admin.group("cutover")
def cutover() -> None:
    """Verify / guide the :4443 cutover (net daemon -> standalone console).

    The cutover hands :4443 from the meeting-scribe net daemon to this console.
    The net daemon keeps the AP + captive :80 + reconcile loop, and exposes WAN
    ops on a loopback listener the console reverse-proxies.
    """


@cutover.command("verify")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable result.")
def cutover_verify(as_json: bool) -> None:
    """Check that :4443 is owned by this console and WAN ops is reachable."""
    import json as _json

    console = _probe_surface("https://127.0.0.1:4443/healthz")
    wan_ops = _probe_surface("http://127.0.0.1:4480/healthz")
    checks = {
        "console_owns_4443": console == "gb10-admin",
        "net_daemon_released_4443": console != "net-daemon-admin",
        "wan_ops_loopback_up": wan_ops == "net-daemon-wan-ops",
    }
    detail = {"4443_surface": console, "4480_surface": wan_ops}
    ok = checks["console_owns_4443"] and checks["wan_ops_loopback_up"]

    if as_json:
        click.echo(_json.dumps({"ok": ok, "checks": checks, "detail": detail}))
    else:
        for name, passed in checks.items():
            click.secho(f"  [{'OK ' if passed else 'XX '}] {name}", fg="green" if passed else "red")
        click.echo(f"  4443 surface: {console or '(unreachable)'}")
        click.echo(f"  4480 surface: {wan_ops or '(unreachable)'}")
        click.secho("cutover verified" if ok else "cutover incomplete", fg="green" if ok else "yellow")
    sys.exit(0 if ok else 1)


@cutover.command("plan")
def cutover_plan() -> None:
    """Print the operator cutover + rollback steps.

    These touch the net daemon (a delladmin user service that owns the AP /
    Wi-Fi), so they are run by the operator, not executed here.
    """
    click.echo(
        "Cutover (net daemon -> standalone console):\n"
        "  1. Deploy this branch to the appliance checkout (/data/repos/sddc-cli).\n"
        "  2. Net daemon env: SCRIBE_NET_DISABLE_ADMIN=1 (release :4443) +\n"
        "     SCRIBE_NET_WAN_OPS=1 (loopback WAN ops on 127.0.0.1:4480).\n"
        "  3. Restart the net daemon (delladmin --user), then: sddc gb10 admin up\n"
        "  4. sddc gb10 admin cutover verify\n\n"
        "Rollback:\n"
        "  unset SCRIBE_NET_DISABLE_ADMIN + SCRIBE_NET_WAN_OPS, restart the net\n"
        "  daemon (it re-binds :4443), then: sddc gb10 admin down\n"
    )


@admin.command("_serve", hidden=True)
def _serve() -> None:
    """Internal: run the console (invoked by the systemd unit's ExecStart)."""
    from sddc.admin_console.serve import run

    run()
