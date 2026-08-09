"""sddc-remote-ctl: the root-owned session/PIN engine (stdlib only).

Runs as root on a support box. Owns every privileged transition so the
unprivileged gate (running as rsupport) can only *ask* it to verify a PIN:

  enable   -> generate PIN, write root-owned session, open the principals
              file, start the connector + support sshd, arm TTL/idle.
  verify-pin (stdin) -> constant-time check + attempt accounting; on success
              return 0 (the gate then execs the shell); on exhaustion tear down.
  disable  -> truncate principals, wipe session, stop connector, kill the
              rsupport process tree. Idempotent.
  status   -> JSON snapshot (used by the panel + the re-bootstrap preserve path).

All session-state transitions are serialized with flock. State is root-owned
0600 under /run (tmpfs). No secrets are ever printed; the PIN is returned by
``enable`` to its caller (the panel) exactly once and only the salted hash is
persisted.

Deferred fortifications (noted, deliberately not implemented yet):
tunnel-token rotation watchdog, Durable-Object rate limiting on the onboarding
Worker, admin-key ssh-agent integration, a scrypt version field in the session
record, and a live customer-transport end-to-end exercise.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from typing import Any

from . import audit, paths

DEFAULT_TTL_S = 4 * 60 * 60  # session hard expiry (4 h)
DEFAULT_IDLE_S = 60 * 60  # idle auto-disable (1 h)
DEFAULT_MAX_ATTEMPTS = 5  # PIN tries before fail-closed teardown
PIN_DIGITS = 6
# Delay (seconds) served BEFORE responding to failed attempt N (1-based). The
# growth makes brute-forcing the PIN over the gate pointless well inside the
# 5-attempt teardown cap.
PIN_BACKOFF_S = (0, 0, 1, 5, 30)
# Consecutive /ready 200s (2 s apart) before the tunnel counts as connected.
READY_STABLE_READS = 2
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1


def _sleep(seconds: float) -> None:
    """All engine waits route through here so tests can observe them; in
    TEST_MODE (and the loopback rehearsal) nothing really sleeps."""
    if paths.TEST_MODE:
        return
    time.sleep(seconds)


def _now() -> float:
    return time.time()


def _hash_pin(pin: str, salt: bytes) -> str:
    return hashlib.scrypt(pin.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32).hex()


@contextmanager
def _locked():
    """flock the ctl lockfile so all state transitions are serialized."""
    paths.ensure_dirs()
    fd = os.open(str(paths.LOCK_FILE), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_session() -> dict[str, Any] | None:
    # OSError covers PermissionError too: a non-root status probe must report
    # "no session" rather than crash (bootstrap calls status before sudo exists).
    try:
        with open(paths.SESSION_FILE) as f:
            return json.load(f)
    except OSError, json.JSONDecodeError:
        return None


def _write_session(data: dict[str, Any]) -> None:
    paths.ensure_dirs()
    tmp = str(paths.SESSION_FILE) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, str(paths.SESSION_FILE))


def _clear_session() -> None:
    try:
        os.unlink(paths.SESSION_FILE)
    except FileNotFoundError:
        pass


def _arm_keys() -> None:
    """Arm the admin pubkey into authorized_keys (access on). No-op if absent."""
    paths.SSH_RS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        pub = open(paths.ADMIN_PUBKEY).read().strip()
    except FileNotFoundError:
        pub = ""
    _write_authorized(pub + "\n" if pub else "")


def _clear_keys() -> None:
    """Clear authorized_keys (access off)."""
    _write_authorized("")


def _write_authorized(content: str) -> None:
    paths.SSH_RS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = str(paths.AUTHORIZED_KEYS) + ".tmp"
    with open(tmp, "w") as f:
        f.write(content)
    # 0600: root-owned, sshd reads it as root. Only the admin pubkey lives here,
    # but 0600 matches the rest of this subsystem's secret-file hygiene rather
    # than leaving it world-readable.
    os.chmod(tmp, 0o600)
    os.replace(tmp, str(paths.AUTHORIZED_KEYS))


def _systemctl(action: str, unit: str) -> None:
    if paths.TEST_MODE:
        return
    if action == "start":
        # The units carry StartLimitBurst so a broken install cannot crashloop
        # forever; clear any tripped limit so a deliberate (re-)enable always
        # gets a fresh set of attempts.
        subprocess.run(["systemctl", "reset-failed", unit], check=False, capture_output=True)
    subprocess.run(["systemctl", action, unit], check=False, capture_output=True)


def _kill_rsupport_tree() -> None:
    """Kill any surviving rsupport processes (not just block new logins)."""
    if paths.TEST_MODE:
        return
    # loginctl terminate-user nukes the whole rsupport session cgroup; fall
    # back to pkill if logind is unavailable.
    subprocess.run(["loginctl", "terminate-user", paths.RSUPPORT_USER], check=False, capture_output=True)
    subprocess.run(["pkill", "-9", "-u", paths.RSUPPORT_USER], check=False, capture_output=True)


# ── session-scoped full sudo for the support account ──────────────────────
#
# The full-sudo grant lives here (written on enable, removed on teardown) rather
# than in the bootstrap-written static sudoers, so it follows the session and
# does not depend on a bootstrap step that can be skipped or fail. The template
# is engine-local on purpose: ctl_impl is copied to /usr/local/lib/sddc WITHOUT
# connector.py, so it cannot import the render helper there.
SESSION_SUDOERS_TEMPLATE = (
    "# Managed by sddc-remote-ctl; present ONLY while a support session is enabled.\n"
    "# Removed on disable/idle/ttl/attempt-exhaust teardown. Reachable solely by the\n"
    "# support account, which is itself reachable solely while a session is live.\n"
    "{user} ALL=(ALL) NOPASSWD: ALL\n"
)


def _render_session_sudoers() -> str:
    return SESSION_SUDOERS_TEMPLATE.format(user=paths.RSUPPORT_USER)


def _visudo_bin() -> str | None:
    """Locate visudo (PATH, then the usual sbin home). None when truly absent."""
    found = shutil.which("visudo")
    if found:
        return found
    return "/usr/sbin/visudo" if os.path.exists("/usr/sbin/visudo") else None


def _grant_session_sudo() -> None:
    """Install the session full-sudo drop-in for the support account.

    Validated with ``visudo -cf`` BEFORE it lands (a malformed file in
    /etc/sudoers.d can break sudo for everyone, so it must never half-write a bad
    one). Best-effort: any failure is audited, never raised, so a session still
    comes up read-only even if the grant cannot be written.
    """
    if paths.TEST_MODE:
        return
    target = paths.SESSION_SUDOERS
    tmp = str(target) + ".tmp"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w") as f:
            f.write(_render_session_sudoers())
        os.chmod(tmp, 0o440)  # sudoers.d files must be root-only, mode 0440
        vis = _visudo_bin()
        if vis is not None:
            chk = subprocess.run([vis, "-cf", tmp], check=False, capture_output=True)
            if chk.returncode != 0:
                os.unlink(tmp)
                audit.record("sudo-grant-failed", "visudo rejected the session sudoers drop-in")
                return
        os.replace(tmp, str(target))
        audit.record("sudo-grant", "session full-sudo enabled for the support account")
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        audit.record("sudo-grant-failed", type(e).__name__)


def _revoke_session_sudo() -> None:
    """Remove the session full-sudo drop-in (and any stale tmp). Idempotent."""
    if paths.TEST_MODE:
        return
    removed = False
    for path, is_target in ((str(paths.SESSION_SUDOERS), True), (str(paths.SESSION_SUDOERS) + ".tmp", False)):
        try:
            os.unlink(path)
            removed = removed or is_target
        except OSError:
            pass
    if removed:
        audit.record("sudo-revoke", "session full-sudo removed")


# ── preflight + connectivity (enable refuses to mint a useless PIN) ───────


def _unit_installed(unit: str) -> bool:
    if paths.TEST_MODE:
        return True
    proc = subprocess.run(["systemctl", "cat", unit], check=False, capture_output=True)
    return proc.returncode == 0


def preflight() -> list[str]:
    """Customer-facing reasons why a support session cannot start (empty = go)."""
    problems = []
    if not paths.is_enrolled():
        problems.append(
            "this device is not registered for remote support yet - re-run bootstrap.sh with internet access, then try again"
        )
    if not _unit_installed(paths.CONNECTOR_UNIT) or not _unit_installed(paths.SUPPORT_SSHD_UNIT):
        problems.append("the remote-support services are not installed - re-run bootstrap.sh, then try again")
    return problems


def _connector_ready() -> bool:
    """True when cloudflared reports a registered edge connection (/ready 200)."""
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://{paths.CONNECTOR_METRICS_ADDR}/ready", timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


def _unit_states() -> str:
    """A one-line `unit=state` summary for both support units (diagnostics on a
    failed enable). Empty in TEST_MODE; never raises."""
    if paths.TEST_MODE:
        return ""
    parts = []
    for unit in (paths.CONNECTOR_UNIT, paths.SUPPORT_SSHD_UNIT):
        try:
            proc = subprocess.run(["systemctl", "is-active", unit], check=False, capture_output=True, text=True)
            parts.append(f"{unit}={(proc.stdout or '').strip() or 'unknown'}")
        except OSError:
            parts.append(f"{unit}=?")
    return " ".join(parts)


def _sshd_listening() -> bool:
    import socket

    try:
        conn = socket.create_connection(("127.0.0.1", paths.SUPPORT_SSHD_PORT), timeout=2)
        conn.close()
        return True
    except OSError:
        return False


def wait_connected(timeout_s: int = 90) -> tuple[bool, str]:
    """Block until the tunnel is registered AND the support sshd answers.

    cloudflared's metrics listener (and its /ready route) can come up before
    the edge registration is durable, so a single 200 is not proof: the tunnel
    counts as connected only after READY_STABLE_READS consecutive 200s at
    least 2 seconds apart. The window is generous (90 s): a cold cloudflared
    establishing its four edge connections over a slow WiFi-STA uplink can take
    well past a minute, and a false-fail here tears the session down and reads
    as flakiness. Returns (ok, customer-facing reason on failure). TEST_MODE
    short-circuits.
    """
    if paths.TEST_MODE:
        return True, ""
    deadline = _now() + timeout_s
    sshd_ok = False
    ready_streak = 0
    while _now() < deadline:
        sshd_ok = sshd_ok or _sshd_listening()
        ready_streak = ready_streak + 1 if _connector_ready() else 0
        if sshd_ok and ready_streak >= READY_STABLE_READS:
            return True, ""
        _sleep(2)
    reasons = []
    if ready_streak < READY_STABLE_READS:
        reasons.append(
            "the secure tunnel could not reach the support service (check this device's internet connection)"
        )
    if not sshd_ok:
        reasons.append("the local support service did not start")
    return False, "; ".join(reasons)


# ── operations ────────────────────────────────────────────────────────────


def enable(
    ttl_s: int = DEFAULT_TTL_S,
    idle_s: int = DEFAULT_IDLE_S,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> str:
    """Arm a session. Returns the 6-digit PIN (caller shows it once)."""
    with _locked():
        pin = f"{secrets.randbelow(10**PIN_DIGITS):0{PIN_DIGITS}d}"
        salt = secrets.token_bytes(16)
        now = _now()
        _write_session(
            {
                "pin_salt": salt.hex(),
                "pin_hash": _hash_pin(pin, salt),
                "created": now,
                "expires_at": now + ttl_s,
                "idle_deadline": now + idle_s,
                "idle_s": idle_s,
                "attempts": 0,
                "max_attempts": max_attempts,
            }
        )
        _arm_keys()
        _grant_session_sudo()  # full sudo for the support account, for THIS session only
        _systemctl("start", paths.SUPPORT_SSHD_UNIT)
        _systemctl("start", paths.CONNECTOR_UNIT)
        audit.record("enable", f"ttl={ttl_s}s idle={idle_s}s max_attempts={max_attempts}")
        return pin


def enable_verified(ttl_s: int = DEFAULT_TTL_S) -> tuple[int, str]:
    """The production enable path: prove connectivity BEFORE minting the PIN.

    Order matters: the units start first and the session is armed only after
    the tunnel registers with the edge and the support sshd answers, so
    (a) a PIN is never shown for a session nobody can reach, and (b) the TTL
    does not tick away while the tunnel is still dialing. Returns (rc, pin):
    rc 0 = pin valid; rc 3 = preflight refused; rc 4 = connectivity failed
    (everything torn back down). Customer-facing reasons go to stderr.
    """
    problems = preflight()
    if problems:
        audit.record("enable-refused", "; ".join(problems))
        for p in problems:
            print(f"remote support cannot start: {p}", file=sys.stderr)
        return 3, ""
    _systemctl("start", paths.SUPPORT_SSHD_UNIT)
    _systemctl("start", paths.CONNECTOR_UNIT)
    ok, why = wait_connected()
    if not ok:
        states = _unit_states()
        audit.record("enable-failed", f"{why}{(' | ' + states) if states else ''}")
        disable()  # fail-closed: no half-armed session
        print(f"remote support could not connect: {why}", file=sys.stderr)
        if states:
            print(f"  (service states: {states})", file=sys.stderr)
        print(
            "remote support has been turned back off. Fix the connection and try again, or re-run bootstrap.sh.",
            file=sys.stderr,
        )
        return 4, ""
    return 0, enable(ttl_s=ttl_s)


def disable() -> None:
    """Tear the session down completely. Idempotent."""
    with _locked():
        had_session = _read_session() is not None
        _teardown()
        audit.record("disable", f"had_session={'yes' if had_session else 'no'}")


def _teardown() -> None:
    """The one fail-closed teardown body (caller holds the lock): clear keys +
    session, drop the sudo grant, stop the units, kill the rsupport tree. All
    local, idempotent."""
    _clear_keys()
    _revoke_session_sudo()  # the support account loses sudo the instant the session ends
    _clear_session()
    _systemctl("stop", paths.CONNECTOR_UNIT)
    _systemctl("stop", paths.SUPPORT_SSHD_UNIT)
    _kill_rsupport_tree()


def _expiry_reason(sess: dict[str, Any], now: float) -> str | None:
    if now >= sess.get("expires_at", 0):
        return "ttl"
    if now >= sess.get("idle_deadline", 0):
        return "idle"
    return None


def _expired(sess: dict[str, Any], now: float) -> bool:
    return _expiry_reason(sess, now) is not None


def _cleanup_expired(reason: str) -> None:
    """Remove an expired session so it never lingers in status() or the panel.

    Same teardown as the failed-PIN exhaust path (nothing here touches the
    network). Best-effort: an unprivileged status probe that cannot tear down
    must still report inactive, so the root ctl heals it on its next pass.
    """
    try:
        _teardown()
        audit.record("expiry-cleanup", f"reason={reason}")
    except OSError:
        pass


# Cap on the command string written to the audit trail (one line per event).
_MAX_AUDIT_CMD_LEN = 240


def _sanitize_command(command: str | None) -> str:
    """A single-line, control-char-free, bounded rendering of the requested
    command for the audit trail. Strips anything non-printable (newlines/tabs/
    escapes) so a crafted SSH_ORIGINAL_COMMAND can neither break the one-line
    audit format nor inject a forged record, and truncates to a sane length.
    An empty/None command (an interactive login shell) renders explicitly."""
    if not command:
        return "(interactive shell)"
    cleaned = "".join(c for c in command if c.isprintable()).strip()
    if not cleaned:
        return "(interactive shell)"
    if len(cleaned) > _MAX_AUDIT_CMD_LEN:
        cleaned = cleaned[:_MAX_AUDIT_CMD_LEN] + "...(truncated)"
    return cleaned


def verify_pin(pin: str, command: str | None = None) -> bool:
    """Check the PIN under lock with attempt accounting. Fail-closed on exhaust.

    Failed attempts are answered with an escalating delay (PIN_BACKOFF_S),
    served after the lock is released so status/disable stay responsive. On
    success the requested command (the gate's SSH_ORIGINAL_COMMAND, sanitized)
    is recorded so the audit trail shows WHAT a support session ran, not just
    that a PIN was accepted.
    """
    ok, delay = _verify_pin_locked(pin, command)
    if delay:
        _sleep(delay)
    return ok


def _verify_pin_locked(pin: str, command: str | None = None) -> tuple[bool, float]:
    with _locked():
        sess = _read_session()
        now = _now()
        if not sess or _expired(sess, now):
            return False, 0
        if sess["attempts"] >= sess["max_attempts"]:
            return False, 0
        salt = bytes.fromhex(sess["pin_salt"])
        ok = hmac.compare_digest(_hash_pin(pin, salt), sess["pin_hash"])
        if ok:
            # ONLY a successful verification extends the idle window; failures
            # must never keep a session alive.
            sess["idle_deadline"] = now + sess["idle_s"]
            _write_session(sess)
            audit.record("verify-pin", f"success attempt={sess['attempts'] + 1}/{sess['max_attempts']}")
            # The shell/command the engineer is about to run, for the audit trail.
            audit.record("session-shell", f"cmd={_sanitize_command(command)}")
            return True, 0
        sess["attempts"] += 1
        n = sess["attempts"]
        audit.record("verify-pin", f"failure attempt={n}/{sess['max_attempts']}")
        if n >= sess["max_attempts"]:
            # fail-closed: exhausted tries tear the whole session down
            _teardown()
            audit.record("disable", f"attempts exhausted ({n}/{sess['max_attempts']})")
        else:
            _write_session(sess)
        return False, PIN_BACKOFF_S[min(n, len(PIN_BACKOFF_S)) - 1]


def status() -> dict[str, Any]:
    """Snapshot for the panel + the re-bootstrap preserve-active check.

    An expired session is also torn down here (idempotent), so stale state
    never lingers in `status` output or on the :4443 card.
    """
    with _locked():
        sess = _read_session()
        now = _now()
        if not sess:
            return {"active": False}
        reason = _expiry_reason(sess, now)
        if reason is not None:
            _cleanup_expired(reason)
            return {"active": False}
        return {
            "active": sess["attempts"] < sess["max_attempts"],
            "expires_at": sess.get("expires_at"),
            "expires_in_s": max(0, int(sess.get("expires_at", now) - now)),
            "idle_in_s": max(0, int(sess.get("idle_deadline", now) - now)),
            "attempts": sess.get("attempts", 0),
            "max_attempts": sess.get("max_attempts", DEFAULT_MAX_ATTEMPTS),
        }


def health() -> dict[str, Any]:
    """Session status + the registration/stack facts the panel and bootstrap
    need to explain WHY support cannot start (instead of a bare active=false)."""
    snap = status()
    snap["enrolled"] = paths.is_enrolled()
    snap["units_installed"] = _unit_installed(paths.CONNECTOR_UNIT) and _unit_installed(paths.SUPPORT_SSHD_UNIT)
    snap["connector_ready"] = True if paths.TEST_MODE else _connector_ready()
    snap["sshd_listening"] = True if paths.TEST_MODE else _sshd_listening()
    # Whether the session full-sudo drop-in is currently present. Should track
    # `active`: a live session has it, a disabled box does not. A mismatch (e.g.
    # the file lingering while inactive) is a drift signal worth seeing.
    try:
        snap["session_sudo"] = paths.SESSION_SUDOERS.exists()
    except OSError:
        snap["session_sudo"] = False
    try:
        meta = json.loads(open(paths.ENROLL_META).read())
        snap["hostname"] = meta.get("hostname")
    except OSError, json.JSONDecodeError, AttributeError:
        pass
    return snap


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for the installed /usr/local/lib/sddc/sddc-remote-ctl."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print("usage: sddc-remote-ctl {enable|disable|verify-pin|status|audit}", file=sys.stderr)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "enable":
        ttl = int(rest[0]) if rest else DEFAULT_TTL_S
        rc, pin = enable_verified(ttl_s=ttl)
        if rc == 0:
            print(pin)  # PIN to stdout for the panel; shown once
        return rc
    if cmd == "disable":
        disable()
        return 0
    if cmd == "verify-pin":
        # PIN arrives on stdin ONLY, never argv (no leak via /proc/<pid>/cmdline).
        # The requested command travels on argv as a SINGLE `--command=<cmd>`
        # token: it is not a secret (it is about to run, visible in `ps`) and must
        # NOT share stdin with the PIN, since stdin is inherited by the executed
        # command. One token keeps the sudoers `verify-pin *` match unambiguous.
        # It is sanitized for the audit trail in _sanitize_command.
        command = None
        if rest and rest[0].startswith("--command="):
            command = rest[0][len("--command=") :]
        pin = sys.stdin.readline().strip()
        return 0 if verify_pin(pin, command=command) else 1
    if cmd == "status":
        print(json.dumps(health()))
        return 0
    if cmd == "audit":
        n = int(rest[0]) if rest else 50
        for line in audit.tail(n):
            print(line)
        return 0
    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
