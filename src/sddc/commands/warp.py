"""Cloudflare WARP WireGuard profile management.

Wraps the ``wgcf`` CLI to register WARP devices, apply WARP+ licenses,
and generate WireGuard ``.conf`` files suitable for import into GL-iNet
routers or any standard WireGuard client.

State is persisted under ``~/.sddc/warp/`` so device registrations
survive across sessions.
"""

import os
import platform
import shutil
import subprocess
from pathlib import Path

import click

from sddc.commands.warp_gate import _assert_uplink_safe_for_warp
from sddc.net import resumable_download

# ── Paths ────────────────────────────────────────────────────

WARP_DIR = Path.home() / ".sddc" / "warp"
ACCOUNT_TOML = WARP_DIR / "wgcf-account.toml"
PROFILE_CONF = WARP_DIR / "wgcf-profile.conf"

# Canonical profile location on a provisioned appliance: a root-owned SYSTEM
# path, not a per-user home. `warp up` hands this path to `sudo nmcli con import`
# (root reads the file), so the invoking user - the delladmin net-daemon/console
# service, or an operator debugging as themselves - never needs read access to
# the WireGuard private key. That is what makes the :4443 WARP toggle work
# regardless of who runs `up`, with no dependency on the age credential store
# (which a real appliance cannot decrypt anyway). Mirrors the sddc.remote
# convention: durable state under /etc, env-overridable for tests.
SYSTEM_WARP_DIR = Path(os.environ.get("SDDC_WARP_DIR", "/etc/sddc/warp"))
SYSTEM_PROFILE_CONF = SYSTEM_WARP_DIR / "wgcf-profile.conf"

# wgcf binary: prefer system PATH, fall back to a persistent copy under
# WARP_DIR (NOT /tmp - that gets wiped on reboot, forcing a re-download from
# GitHub on every invocation over the flaky captive uplink).
WGCF_BIN = shutil.which("wgcf") or str(WARP_DIR / "wgcf")

# wgcf release "latest" redirect (resolves to the tagged release URL without
# hitting the rate-limited GitHub REST API).
_WGCF_RELEASE_LATEST = "https://github.com/ViRb3/wgcf/releases/latest"


# ── Helpers ──────────────────────────────────────────────────


def _run(
    cmd: list[str],
    *,
    check: bool = True,
    timeout: int = 30,
    input_text: str | None = None,
) -> tuple[int, str, str]:
    """Run a command. Returns (rc, stdout, stderr)."""
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        input=input_text,
    )
    if check and proc.returncode != 0:
        raise click.ClickException(f"Command failed (rc={proc.returncode}): {' '.join(cmd)}\n{proc.stderr.strip()}")
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _step(msg: str) -> None:
    click.echo(click.style(f"→ {msg}", fg="cyan"))


def _ok(msg: str) -> None:
    click.echo(click.style(f"  ✓ {msg}", fg="green"))


def _warn(msg: str) -> None:
    click.echo(click.style(f"  ! {msg}", fg="yellow"))


def _ensure_wgcf() -> str:
    """Return the path to the wgcf binary, installing it if necessary."""
    existing = shutil.which("wgcf")
    if existing:
        return existing

    if Path(WGCF_BIN).is_file():
        return WGCF_BIN

    _step("Installing wgcf...")
    arch = platform.machine()
    arch_map = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
    go_arch = arch_map.get(arch)
    if not go_arch:
        raise click.ClickException(f"Unsupported architecture: {arch}")

    # Resolve the latest release tag via the releases/latest *redirect* rather
    # than the GitHub REST API. The unauthenticated API is aggressively rate
    # limited (HTTP 403), which is what used to make this hang/fail; the
    # redirect endpoint has no such limit.
    rc, effective_url, err = _run(
        ["curl", "-fsSL", "-o", "/dev/null", "-w", "%{url_effective}", _WGCF_RELEASE_LATEST],
        check=False,
        timeout=30,
    )
    tag = effective_url.rsplit("/tag/", 1)[-1].strip() if rc == 0 else ""
    if rc != 0 or "/tag/" not in effective_url or not tag:
        raise click.ClickException(f"Could not resolve latest wgcf release tag: {err or effective_url}")

    version = tag.lstrip("v")
    download_url = f"https://github.com/ViRb3/wgcf/releases/download/{tag}/wgcf_{version}_linux_{go_arch}"

    _ensure_warp_dir()
    dest = WARP_DIR / "wgcf"
    # Resumable + retrying (wgcf publishes no per-asset checksum file, so no
    # sha gate here; the binary is small and the retry covers a flaky link).
    ok, detail = resumable_download(download_url, dest, label="wgcf", max_time=120, executable=True)
    if not ok:
        raise click.ClickException(detail)
    _ok(f"installed wgcf to {dest}")
    return str(dest)


def _wgcf(args: list[str], *, check: bool = True, input_text: str | None = None) -> tuple[int, str, str]:
    """Run wgcf with the account config from WARP_DIR, ensuring wgcf is installed."""
    binary = _ensure_wgcf()
    cmd = [binary, *args, "--config", str(ACCOUNT_TOML)]
    # wgcf writes output files (profile.conf) to CWD, so run from WARP_DIR
    _ensure_warp_dir()
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        input=input_text,
        cwd=str(WARP_DIR),
    )
    if check and proc.returncode != 0:
        raise click.ClickException(f"Command failed (rc={proc.returncode}): {' '.join(cmd)}\n{proc.stderr.strip()}")
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _ensure_warp_dir() -> None:
    WARP_DIR.mkdir(parents=True, exist_ok=True)


def resolve_profile_conf() -> Path:
    """The profile path `warp up` should import.

    Prefer the canonical SYSTEM path (present on a provisioned appliance,
    readable by root at import time regardless of who runs `up`); fall back to
    the legacy per-user home profile so a dev checkout keeps working. Returns the
    SYSTEM path when neither exists, so error messages point at the canonical
    location.
    """
    if SYSTEM_PROFILE_CONF.exists():
        return SYSTEM_PROFILE_CONF
    if PROFILE_CONF.exists():
        return PROFILE_CONF
    return SYSTEM_PROFILE_CONF


def _install_system_profile(text: str) -> None:
    """Write the WireGuard profile to the root-owned SYSTEM path via sudo.

    wgcf generates into the user dir (it writes to its CWD); this copies the
    result up to ``/etc/sddc/warp/wgcf-profile.conf`` as ``root:root`` mode 0640
    so the WG private key is not world-readable while root (the nmcli importer)
    can still read it. Best-effort dir create + atomic-ish install from a temp
    file, so a partially written profile never lands at the canonical path.
    """
    import tempfile

    SYSTEM_WARP_DIR_str = str(SYSTEM_WARP_DIR)
    _run(["sudo", "install", "-d", "-o", "root", "-g", "root", "-m", "755", SYSTEM_WARP_DIR_str], check=False)
    with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as tf:
        tf.write(text)
        tmp = tf.name
    try:
        rc, _, err = _run(
            ["sudo", "install", "-o", "root", "-g", "root", "-m", "640", tmp, str(SYSTEM_PROFILE_CONF)],
            check=False,
        )
        if rc != 0:
            raise click.ClickException(f"could not install WARP profile to {SYSTEM_PROFILE_CONF}: {err.strip()[:200]}")
    finally:
        Path(tmp).unlink(missing_ok=True)


def _read_profile_text(profile: Path) -> str | None:
    """Read a profile, falling back to ``sudo cat`` for the root-owned system
    profile (0640) that the invoking user cannot read directly. None on failure."""
    try:
        return profile.read_text()
    except PermissionError:
        rc, out, _ = _run(["sudo", "cat", str(profile)], check=False)
        return out if rc == 0 else None
    except OSError:
        return None


def _redact_profile(text: str) -> str:
    """Mask the ``PrivateKey`` line so ``status`` never prints the WG secret by
    default (the system profile is 0640 specifically to protect it)."""
    lines = []
    for line in text.splitlines():
        if line.strip().lower().startswith("privatekey"):
            key, sep, _rest = line.partition("=")
            lines.append(f"{key}{sep} [REDACTED]" if sep else line)
        else:
            lines.append(line)
    return "\n".join(lines)


# ── Command group ────────────────────────────────────────────


@click.group("warp")
def warp():
    """Cloudflare WARP WireGuard profile management.

    Register devices, apply WARP+ licenses, and generate WireGuard
    configs for GL-iNet routers or any standard WireGuard client.
    """


@warp.command()
@click.option(
    "--license-key", "-l", default=None, help="WARP+ license key (from 1.1.1.1 app). Omit for free-tier WARP."
)
def register(license_key: str | None):
    """Register a new WARP device with Cloudflare.

    Creates a WARP account and stores credentials in
    ``~/.sddc/warp/wgcf-account.toml``.

    \b
    Without --license-key: free-tier WARP (still encrypts all traffic).
    With --license-key:    WARP+ (optimised routing via Argo network).

    \b
    Example:
        sddc gb10 warp register
        sddc gb10 warp register --license-key aBC1d2E3-fGH4i5J6-kLM7n8O9
    """
    _ensure_warp_dir()

    if ACCOUNT_TOML.exists():
        raise click.ClickException(
            f"Account already registered: {ACCOUNT_TOML}\n"
            "  Run 'sddc gb10 warp status' to inspect, or 'sddc gb10 warp unregister' to start fresh."
        )

    _step("Registering new WARP device...")
    _wgcf(["register"], input_text="y\n")
    _ok(f"registered - credentials saved to {ACCOUNT_TOML}")

    if license_key:
        _step(f"Applying WARP+ license {license_key[:8]}...")
        rc, out, err = _wgcf(["update", "--license-key", license_key], check=False)
        if rc != 0:
            _warn(
                f"WARP+ license failed - continuing with free-tier WARP.\n"
                f"    {err.splitlines()[-1] if err else 'unknown error'}\n"
                f"    Fix the issue then run: sddc gb10 warp license {license_key}"
            )
        else:
            _ok("WARP+ license applied")
    else:
        click.echo("  (free-tier WARP - upgrade later with 'sddc gb10 warp license')")

    rc, out, _ = _wgcf(["status"], check=False)
    if rc == 0:
        click.echo()
        click.echo(out)


@warp.command()
@click.argument("license_key")
def license(license_key: str):
    """Apply a WARP+ license key to the registered device.

    Get your license key from the 1.1.1.1 iOS/Android app:
    Settings → Account → Key.

    \b
    Example:
        sddc gb10 warp license aBC1d2E3-fGH4i5J6-kLM7n8O9
    """
    if not ACCOUNT_TOML.exists():
        raise click.ClickException("No WARP device registered. Run 'sddc gb10 warp register' first.")

    _step(f"Applying WARP+ license {license_key[:8]}...")
    rc, out, err = _wgcf(["update", "--license-key", license_key], check=False)
    if rc != 0:
        # Common failure: too many devices on this license (max 5)
        raise click.ClickException(
            f"Failed to apply license (rc={rc}).\n"
            f"  {err}\n\n"
            "  Common causes:\n"
            "  • License key has 5 devices already - remove one in the 1.1.1.1 app\n"
            "  • Typo in the license key"
        )
    _ok("WARP+ license applied")

    rc, out, _ = _wgcf(["status"], check=False)
    if rc == 0:
        click.echo()
        click.echo(out)


@warp.command()
@click.option(
    "--output", "-o", type=click.Path(), default=None, help="Write config to a custom path instead of the default."
)
def generate(output: str | None):
    """Generate a WireGuard .conf from the registered WARP account.

    The config is written to ``~/.sddc/warp/wgcf-profile.conf`` by
    default, and printed to stdout. Use ``-o`` to write to a custom
    path (e.g. for direct SCP to a router).

    \b
    The generated config uses:
        AllowedIPs = 0.0.0.0/0, ::/0    (full tunnel)
        DNS        = 1.1.1.1             (Cloudflare DNS)
        MTU        = 1280                (safe for most paths)
    """
    if not ACCOUNT_TOML.exists():
        raise click.ClickException("No WARP device registered. Run 'sddc gb10 warp register' first.")

    _step("Generating WireGuard profile...")
    _wgcf(["generate"])
    _ok(f"profile written to {PROFILE_CONF}")

    conf_text = PROFILE_CONF.read_text()

    if output:
        dest = Path(output)
        dest.write_text(conf_text)
        _ok(f"copied to {dest}")

    click.echo()
    click.echo(click.style("── WireGuard Config ──", fg="cyan", bold=True))
    click.echo(conf_text)
    click.echo(click.style("──────────────────────", fg="cyan"))
    click.echo()
    click.echo("Import this into your GL-iNet admin panel:")
    click.echo("  VPN → WireGuard Client → Set Up WireGuard Manually")


@warp.command("import")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, resolve_path=True))
@click.option(
    "--key",
    "store_key",
    default="WARP_WG_CONFIG_B64",
    show_default=True,
    help="age-store key to save the config under (base64-encoded).",
)
def import_config(path: str, store_key: str):
    """Import an existing WireGuard WARP .conf and store it in the age vault.

    DEV convenience only, off the appliance runtime path: production resolves the
    profile from the system path (see ``warp setup``/``warp up``), which needs no
    age key. For WARP credentials generated elsewhere (vs. register+generate).
    Validates the config, base64-stores the full text (it holds a private key) in
    the encrypted credential store, and writes it to
    ~/.sddc/warp/wgcf-profile.conf (0600). Recover later with ``warp restore``.
    """
    import base64

    from sddc.creds import CredsError, set_credentials

    text = Path(path).read_text(encoding="utf-8")
    if "[Interface]" not in text or "PrivateKey" not in text or "[Peer]" not in text:
        raise click.ClickException(f"{path} is not a WireGuard config ([Interface]/[Peer]/PrivateKey expected)")
    try:
        set_credentials({store_key: base64.b64encode(text.encode()).decode()})
    except CredsError as e:
        raise click.ClickException(str(e)) from e
    _ensure_warp_dir()
    PROFILE_CONF.write_text(text)
    PROFILE_CONF.chmod(0o600)
    _ok(f"imported WARP config → age key {store_key} + {PROFILE_CONF}")


@warp.command()
@click.option(
    "--key",
    "store_key",
    default="WARP_WG_CONFIG_B64",
    show_default=True,
    help="age-store key to read the config from (base64-encoded).",
)
def restore(store_key: str):
    """Restore the stored WARP .conf from the age vault to ~/.sddc/warp.

    DEV convenience only, off the appliance runtime path (the appliance resolves
    the profile from the system path and cannot decrypt the vault anyway).
    Inverse of ``import``. Writes wgcf-profile.conf (0600).
    """
    import base64

    from sddc.creds import get_credential

    b64 = get_credential(store_key)
    if not b64:
        raise click.ClickException(f"no WARP config in the age store under {store_key!r}")
    try:
        text = base64.b64decode(b64).decode()
    except Exception as e:
        raise click.ClickException(f"stored WARP config is not valid base64: {e}") from e
    _ensure_warp_dir()
    PROFILE_CONF.write_text(text)
    PROFILE_CONF.chmod(0o600)
    _ok(f"restored WARP config from age key {store_key} → {PROFILE_CONF}")


@warp.command()
def setup():
    """Provision a free-tier WARP profile at the system path, tunnel left DOWN.

    Idempotent first-boot step (run at onboard): ensures a usable WireGuard
    profile exists at the canonical system path (``/etc/sddc/warp``) so the :4443
    WARP toggle can bring it up regardless of which user runs it, with no
    dependency on the age credential store. It does NOT activate the tunnel (WARP
    stays off by default, operator-driven).

    Idempotency is keyed on a USABLE system profile. An account-only or
    legacy-home-only box is a partial/failed provisioning state that this
    repairs rather than skips, and it never re-registers over an existing WARP+
    profile.
    """
    # Already provisioned: a usable system profile is present, nothing to do.
    if SYSTEM_PROFILE_CONF.exists():
        _ok(f"WARP already configured ({SYSTEM_PROFILE_CONF}); leaving it untouched")
        return

    # Repair ladder to reach a system profile without clobbering an existing
    # WARP+ registration:
    #   1. a legacy home profile exists -> copy it up (heals boxes provisioned
    #      before the system path, which only ever wrote the per-user home).
    if PROFILE_CONF.exists():
        _install_system_profile(PROFILE_CONF.read_text(encoding="utf-8"))
        _ok(f"migrated existing WARP profile to {SYSTEM_PROFILE_CONF}; tunnel left DOWN")
        click.echo("  Bring it up from the :4443 WARP card, or with `sddc gb10 warp up`.")
        return

    #   2. an account exists (but no profile anywhere) -> generate from it.
    #   3. nothing -> full register, then generate.
    _ensure_warp_dir()
    if not ACCOUNT_TOML.exists():
        _step("Registering a free-tier WARP device (no license)...")
        _wgcf(["register"], input_text="y\n")
        _ok(f"registered - credentials saved to {ACCOUNT_TOML}")

    _step("Generating the WireGuard profile...")
    _wgcf(["generate"])
    _install_system_profile(PROFILE_CONF.read_text(encoding="utf-8"))
    _ok(f"WARP profile installed at {SYSTEM_PROFILE_CONF}; tunnel left DOWN")
    click.echo("  Bring it up from the :4443 WARP card, or with `sddc gb10 warp up`.")


_WG_CON_NAME = "wgcf-profile"

# Split-tunnel: keep LOCAL / private traffic OFF the WARP tunnel so the
# wired-LAN admin path (SSH + :443/:4443) survives `warp up`. The wgcf
# profile installs full-tunnel policy routing (fwmark -> table 52046 +
# `suppress_prefixlength 0`), which suppresses only the DEFAULT route in
# main - so a same-subnet client still works, but a LAN client reached
# via the site gateway (a different RFC1918 subnet) would be tunnelled
# and black-holed. We add higher-precedence `ip rule`s that send ALL
# RFC1918 (+ link-local) to the main table, so local/admin/AP traffic
# always routes locally while only public internet egresses via WARP.
# Tracked by a fixed priority band so teardown removes them cleanly.
_WARP_LOCAL_CIDRS: tuple[str, ...] = (
    "10.0.0.0/8",  # AP (10.42/16) + crossover (10.88/24) + general private
    "172.16.0.0/12",
    "192.168.0.0/16",  # typical venue/home LAN
    "169.254.0.0/16",  # link-local
)
_WARP_RULE_PRIO_BASE = 1000  # below NM's wg rules (~31178) -> consulted first


def install_warp_split_tunnel_rules() -> list[int]:
    """Route all RFC1918 + link-local to the main table (local), so WARP
    only carries public internet. Idempotent (delete-then-add by fixed
    priority). Returns the priorities installed."""
    prios: list[int] = []
    for i, cidr in enumerate(_WARP_LOCAL_CIDRS):
        prio = _WARP_RULE_PRIO_BASE + i
        # Idempotent re-up: delete any stale rule at this priority first.
        subprocess.run(
            ["sudo", "ip", "rule", "del", "priority", str(prio)],
            capture_output=True,
            text=True,
            check=False,
        )
        rc, _, err = _run(
            ["sudo", "ip", "rule", "add", "to", cidr, "table", "main", "priority", str(prio)],
            check=False,
        )
        if rc != 0:
            _warn(f"split-tunnel: could not add rule for {cidr}: {err.strip()[:120]}")
        else:
            prios.append(prio)
    return prios


def remove_warp_split_tunnel_rules() -> None:
    """Remove the split-tunnel ip rules (best-effort, idempotent)."""
    for i in range(len(_WARP_LOCAL_CIDRS)):
        subprocess.run(
            ["sudo", "ip", "rule", "del", "priority", str(_WARP_RULE_PRIO_BASE + i)],
            capture_output=True,
            text=True,
            check=False,
        )


def _nm_connection_exists(name: str) -> bool:
    proc = subprocess.run(
        ["nmcli", "-t", "-f", "NAME", "con", "show"],
        capture_output=True,
        text=True,
        check=False,
    )
    return name in {line.split(":", 1)[0] for line in proc.stdout.splitlines()}


def _nm_connection_active(name: str) -> bool:
    """True when ``name`` is currently an ACTIVE NM connection (not just present
    on disk). Used to snapshot pre-state before ``up`` mutates anything, so a
    failed readiness probe never tears down a tunnel this call did not start."""
    proc = subprocess.run(
        ["nmcli", "-t", "-f", "NAME", "con", "show", "--active"],
        capture_output=True,
        text=True,
        check=False,
    )
    return name in {line.split(":", 1)[0] for line in proc.stdout.splitlines()}


_TRACE_URL = "https://www.cloudflare.com/cdn-cgi/trace"
# Post-up readiness budget. Kept small on purpose: the net daemon bounds
# `sddc gb10 warp up` at 45s (admin_warp.post_warp_up) and the :4443 proxy at 55s
# (warp_proxy._WARP_READ_TIMEOUT), so a slow `nmcli con up` plus this gate plus a
# possible rollback must all stay well under 45s.
_WARP_READY_BUDGET_S = 8.0


def _warp_trace_fields(timeout: int = 5) -> dict[str, str] | None:
    """Fetch the Cloudflare trace and parse its ``key=value`` body, or None if
    the endpoint is unreachable."""
    rc, out, _ = _run(["curl", "-4", "-s", "--max-time", str(timeout), _TRACE_URL], check=False)
    if rc != 0 or not out:
        return None
    fields: dict[str, str] = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            fields[k] = v
    return fields


def _warp_egress_active(timeout: int = 3) -> bool:
    """One probe: is public egress actually riding WARP right now? True when the
    trace reports ``warp=on`` (WARP) or ``warp=plus`` (WARP+); both mean active."""
    fields = _warp_trace_fields(timeout=timeout)
    return bool(fields) and fields.get("warp", "") in ("on", "plus")


def _wait_for_warp_egress(budget_s: float = _WARP_READY_BUDGET_S) -> bool:
    """Poll until public egress rides WARP, up to ``budget_s``. Returns True once
    ``warp=on``/``warp=plus`` is observed, False if the budget elapses first.

    This closes two failure modes at once: the ~5s first-browse DNS stall (``up``
    used to return before the WireGuard handshake completed, so the first query
    fell into a not-yet-ready tunnel) and the silent black-hole (a tunnel that
    claims the default route but never passes traffic, e.g. when the uplink
    blocks WireGuard UDP 2408)."""
    import time

    deadline = time.monotonic() + budget_s
    while True:
        if _warp_egress_active():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(1.0)


def _teardown_warp(delete_connection: bool = True) -> None:
    """Deactivate the WARP tunnel and clear its split-tunnel rules.

    Shared by ``warp down`` and the ``warp up`` readiness-rollback path. Always
    removes the split-tunnel ip rules first (they must never outlive the tunnel).
    With ``delete_connection`` True (default) it also deletes the NM connection
    and flushes any residual link so nothing can auto-up at boot; with False it
    keeps the connection but pins autoconnect off. Idempotent.
    """
    remove_warp_split_tunnel_rules()
    if not _nm_connection_exists(_WG_CON_NAME):
        _warn(f"NM connection {_WG_CON_NAME!r} not present; nothing to do")
        return
    subprocess.run(["sudo", "nmcli", "con", "down", _WG_CON_NAME], check=False)
    if not delete_connection:
        # Defensive: ensure autoconnect stays off even when keeping the
        # connection. Symmetric with the hard-lock in ``up``.
        subprocess.run(
            [
                "sudo",
                "nmcli",
                "con",
                "modify",
                _WG_CON_NAME,
                "connection.autoconnect",
                "no",
                "connection.autoconnect-retries",
                "0",
            ],
            check=False,
        )
        _ok("WARP tunnel down (NM connection preserved, autoconnect=no)")
        return
    rc, _, err = _run(["sudo", "nmcli", "con", "delete", _WG_CON_NAME], check=False)
    if rc != 0:
        _warn(
            f"nmcli con delete {_WG_CON_NAME!r} failed: {err.strip()[:200]} "
            f"(connection was deactivated but persists on disk; next boot "
            f"may auto-re-up if autoconnect drifts)"
        )
    else:
        _ok(f"WARP tunnel down and NM connection deleted ({_WG_CON_NAME})")
    # Enumerate-and-flush any residual tunnel artifact so the default
    # route can never stay pointed into a half-torn-down wgcf-profile
    # (deleting the link drops every route bound to it in any table).
    link = _run(["ip", "link", "show", _WG_CON_NAME], check=False)
    if link[0] == 0:
        _run(["sudo", "ip", "link", "del", _WG_CON_NAME], check=False)
        _ok(f"flushed residual {_WG_CON_NAME} link + its routes")


@warp.command()
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Skip the captive-portal connectivity gate. Use ONLY when you know "
    "the uplink is fine and the probe is misclassifying it (e.g. a "
    "transparent proxy that breaks the NM check URL). Misusing this "
    "flag on a real captive uplink will silently sabotage DNS for "
    "the whole appliance.",
)
@click.option(
    "--no-wait",
    "no_wait",
    is_flag=True,
    default=False,
    help="Skip the post-up readiness gate (do not wait to confirm egress "
    "actually rides WARP). Returns as soon as the tunnel is activated.",
)
def up(force: bool, no_wait: bool):
    """Bring up the WARP WireGuard tunnel via NetworkManager.

    Idempotent: resolves the on-disk profile (system path, else legacy home),
    imports the ``wgcf-profile`` NM connection if missing, and activates it. Sets
    ``autoconnect=no`` so the operator drives ordering instead of NM
    racing the STA bring-up. Inverse: ``sddc gb10 warp down``.

    \b
    Captive-portal gate:
      Before any NM mutation, probes the current default-route iface
      against NM's connectivity-check URL. Refuses to start unless the
      probe returns ``full``. This prevents the historical failure mode
      where WARP came up across a hotel captive uplink, claimed the
      default route + DNS=1.1.1.1, and made the appliance unreachable
      because wgcf couldn't tunnel through the portal intercept. Pass
      ``--force`` to bypass (rare).
    """
    # Step 0: captive-portal gate. Runs BEFORE any nmcli mutation so a
    # rejection leaves NetworkManager untouched.
    if not force:
        _assert_uplink_safe_for_warp()
    else:
        _warn("--force: skipping captive-portal gate; assuming uplink is OK")

    # Snapshot pre-state BEFORE any mutation: if the tunnel is already active,
    # this is an idempotent re-up and a failed readiness probe must NOT tear a
    # working tunnel down (see the readiness gate below).
    pre_active = _nm_connection_active(_WG_CON_NAME)

    # Step 1: resolve the on-disk profile (system path, else legacy home). No
    # age-store fallback: a provisioned appliance cannot decrypt the vault, and
    # `warp setup` (run at onboard) seeds the system path. Root reads the file at
    # `nmcli con import` time, so the invoking user needs no read access to it.
    profile = resolve_profile_conf()
    if not profile.exists():
        raise click.ClickException(
            f"no WARP profile at {SYSTEM_PROFILE_CONF} (or legacy {PROFILE_CONF}); run `sddc gb10 warp setup` first."
        )

    # Step 2: import as an NM connection if not already present.
    if not _nm_connection_exists(_WG_CON_NAME):
        rc, _, err = _run(
            ["sudo", "nmcli", "con", "import", "type", "wireguard", "file", str(profile)],
            check=False,
        )
        if rc != 0:
            raise click.ClickException(f"nmcli import failed: {err.strip()[:200]}")

    # Step 3: hard-lock autoconnect=OFF. The historical failure mode was
    # NM auto-activating wgcf-profile at boot before the STA was even
    # associated, claiming the default route + DNS=1.1.1.1, and turning
    # the appliance into a dead box because wgcf can't tunnel through a
    # captive intercept. With ``autoconnect=no`` AND
    # ``autoconnect-retries=0`` the connection stays purely
    # operator-driven - it only comes up when ``sddc gb10 warp up`` says
    # so, after the captive-portal gate passes.
    subprocess.run(
        [
            "sudo",
            "nmcli",
            "con",
            "modify",
            _WG_CON_NAME,
            "connection.autoconnect",
            "no",
            "connection.autoconnect-retries",
            "0",
            "connection.autoconnect-priority",
            "0",
        ],
        check=False,
    )

    # Step 4: bring it up.
    rc, _, err = _run(["sudo", "nmcli", "con", "up", _WG_CON_NAME], check=False)
    if rc != 0:
        raise click.ClickException(f"nmcli up wgcf-profile failed: {err.strip()[:200]}")

    # Step 5: split-tunnel - keep LAN/admin/AP (RFC1918) off the tunnel so
    # the wired-LAN admin path survives WARP being up. Only public
    # internet egresses via WARP.
    prios = install_warp_split_tunnel_rules()

    # Step 6: readiness gate. `nmcli con up` returns before the WireGuard
    # handshake to the edge completes, so returning here would (a) leave the
    # first browse/DNS query stalling ~5s in a not-yet-ready tunnel and (b) hide
    # a black-hole (tunnel up, no egress) as success. Wait until egress actually
    # rides WARP before declaring success.
    if no_wait:
        _ok(
            f"WARP tunnel up ({_WG_CON_NAME}); LAN/private kept local "
            f"(split-tunnel rules {prios}); readiness gate skipped (--no-wait)"
        )
        return
    if _wait_for_warp_egress():
        # Flush the resolver so systemd-resolved re-queries cleanly on the warm
        # tunnel instead of eating a stale-server timeout on the first lookup.
        subprocess.run(["resolvectl", "flush-caches"], check=False)
        _ok(
            f"WARP tunnel up ({_WG_CON_NAME}); egress confirmed via WARP; "
            f"LAN/private kept local (split-tunnel rules {prios})"
        )
        return
    # Readiness failed: the tunnel is up but not passing traffic.
    if pre_active:
        # This call did not start the tunnel (it was already active). Do NOT
        # delete a pre-existing connection on a transient trace failure.
        _warn(
            "WARP was already active before this call and egress is not "
            "confirmed via WARP right now; leaving the existing tunnel in place. "
            "Re-check with `sddc gb10 warp status` / `sddc gb10 warp trace`."
        )
        return
    # This call brought the tunnel up and it is black-holing. Roll back only what
    # this invocation created, then fail loudly.
    _teardown_warp(delete_connection=True)
    raise click.ClickException(
        f"WARP came up but no egress after ~{int(_WARP_READY_BUDGET_S)}s; left OFF. "
        "The uplink may block WireGuard UDP 2408."
    )


@warp.command()
@click.option(
    "--keep-profile",
    is_flag=True,
    default=False,
    help="Deactivate the WARP tunnel but keep the NM connection on disk "
    "with autoconnect=no. Without this flag, ``warp down`` also "
    "DELETES the NM connection so it can never be auto-activated "
    "by NetworkManager at boot. The .conf in the age store + "
    "~/.sddc/warp/wgcf-profile.conf is unaffected; the next "
    "``warp up`` re-imports cleanly.",
)
def down(keep_profile: bool):
    """Take the WARP WireGuard tunnel down and remove the NM connection.

    The historical failure mode this hardens against: NM auto-activating
    a leftover wgcf-profile at boot before the STA is associated, which
    then claims the default route + DNS=1.1.1.1 and bricks connectivity
    because wgcf can't tunnel through a captive uplink. Deleting the
    NM connection on ``down`` eliminates the entire auto-activation
    surface - no connection on disk means no autoconnect race possible.
    """
    _teardown_warp(delete_connection=not keep_profile)


@warp.command()
@click.option(
    "--account",
    "show_account",
    is_flag=True,
    default=False,
    help="Also query Cloudflare for account/device detail (a network round-trip "
    "of a few seconds). Off by default so status answers instantly.",
)
@click.option(
    "--show-secrets",
    "show_secrets",
    is_flag=True,
    default=False,
    help="Print the full WireGuard config INCLUDING the PrivateKey. Off by "
    "default: the config is shown with the private key redacted.",
)
def status(show_account: bool, show_secrets: bool):
    """Show the current WARP device and account status."""
    if not ACCOUNT_TOML.exists() and not resolve_profile_conf().exists():
        click.echo(click.style("No WARP device registered.", fg="yellow"))
        click.echo("  Run: sddc gb10 warp setup")
        return

    # Report the live tunnel state first - this needs no wgcf binary and no
    # network round-trip, so it always answers instantly even on a flaky uplink.
    _step("Checking WARP tunnel state...")
    rc, con_state, _ = _run(
        ["nmcli", "-t", "-g", "GENERAL.STATE", "con", "show", _WG_CON_NAME],
        check=False,
    )
    if rc == 0 and con_state.startswith("activated"):
        _ok(f"NM connection {_WG_CON_NAME!r} is activated")
    else:
        _warn(f"NM connection {_WG_CON_NAME!r} is not active ({con_state or 'absent'})")

    # Check if traffic is actually routed through WARP (single curl, short timeout).
    _step("Checking if traffic is routed through WARP...")
    rc, trace, _ = _run(
        ["curl", "-s", "--max-time", "5", "https://www.cloudflare.com/cdn-cgi/trace"],
        check=False,
    )
    if rc == 0 and trace:
        warp_line = next((line for line in trace.splitlines() if line.startswith("warp=")), None)
        # warp= is one of: off | on (WARP) | plus (WARP+). Both on and plus mean active.
        if warp_line and warp_line.split("=", 1)[1] in ("on", "plus"):
            _ok(f"WARP is active ({warp_line})")
        elif warp_line:
            _warn(f"WARP not active ({warp_line})")
        else:
            _warn("Could not determine WARP status from trace")
        colo_line = next((line for line in trace.splitlines() if line.startswith("colo=")), None)
        if colo_line:
            click.echo(f"  Edge: {colo_line}")
    else:
        _warn("Could not reach Cloudflare trace endpoint")

    profile = resolve_profile_conf()
    if profile.exists():
        click.echo()
        click.echo(click.style("── Current WireGuard Config ──", fg="cyan", bold=True))
        text = _read_profile_text(profile)
        if text is None:
            click.echo(f"  {profile} present (could not read)")
        else:
            click.echo(text if show_secrets else _redact_profile(text))

    # Account-level detail is a nice-to-have that costs a Cloudflare round-trip
    # (a few seconds), so it is opt-in via --account. The :4443 WARP card polls
    # status on a timer and must never pay this per refresh. Also needs the wgcf
    # binary; only query when it is already present so status never triggers a
    # download mid-run (that is what used to hang on a captive uplink).
    if not show_account:
        return
    if shutil.which("wgcf") or Path(WGCF_BIN).is_file():
        click.echo()
        _step("Querying WARP account status...")
        rc, out, err = _wgcf(["status"], check=False)
        if rc == 0:
            click.echo()
            click.echo(out)
        else:
            _warn(f"wgcf status failed: {err}")
    else:
        click.echo()
        _warn("wgcf binary not installed - skipping account detail")
        click.echo("  Run 'sddc gb10 warp register' or 'sddc gb10 warp generate' to install it.")


@warp.command()
def trace():
    """Quick check: is outbound traffic going through WARP?"""
    fields = _warp_trace_fields(timeout=5)
    if fields is None:
        raise click.ClickException("Could not reach Cloudflare trace endpoint")

    warp_status = fields.get("warp", "unknown")
    # warp= is one of: off | on (WARP) | plus (WARP+). Both on and plus mean active.
    is_on = warp_status in ("on", "plus")

    click.echo(click.style("WARP Trace", fg="cyan", bold=True))
    click.echo()
    click.echo(f"  WARP:     {click.style(warp_status, fg='green' if is_on else 'red')}")
    click.echo(f"  IP:       {fields.get('ip', 'unknown')}")
    click.echo(f"  Edge:     {fields.get('colo', 'unknown')}")
    click.echo(f"  Location: {fields.get('loc', 'unknown')}")
    click.echo(f"  TLS:      {fields.get('tls', 'unknown')}")
    click.echo(f"  Gateway:  {fields.get('gateway', 'unknown')}")


# ── Zero Trust client cleanup (transitional) ───────────────────────────────
#
# The appliance no longer uses the Zero Trust `warp-cli` client. wgcf WARP is
# the single egress model (see `warp up`): kernel WireGuard, so it actually
# routes forwarded AP-client traffic, which the userspace warp-cli netstack
# never did. The only `zt` verb that remains is a cleanup path to fully remove
# a previously-enrolled client from existing boxes. Remote support is
# `cloudflared` (a separate connector), untouched by any of this.


@warp.group("zt")
def zt():
    """Zero Trust WARP client cleanup (transitional)."""


@zt.command("remove")
def zt_remove():
    """Remove the Zero Trust WARP client from this box (disconnect, unenroll, disable).

    Idempotent and best-effort: disconnects warp-cli, deletes the device
    registration, stops and disables warp-svc, and removes the MDM config at
    /var/lib/cloudflare-warp/mdm.xml (it holds an enrollment secret). Leaves
    cloudflared (remote support) alone. A box with no client present is a no-op.
    """
    if not shutil.which("warp-cli") and not Path("/var/lib/cloudflare-warp").exists():
        _ok("no Zero Trust WARP client present; nothing to remove")
        return
    steps = (
        (["warp-cli", "--accept-tos", "disconnect"], "disconnect warp-cli"),
        (["warp-cli", "--accept-tos", "registration", "delete"], "delete device registration"),
        (["sudo", "systemctl", "stop", "warp-svc"], "stop warp-svc"),
        (["sudo", "systemctl", "disable", "warp-svc"], "disable warp-svc"),
        (["sudo", "rm", "-f", "/var/lib/cloudflare-warp/mdm.xml"], "remove mdm.xml (enrollment secret)"),
    )
    for argv, label in steps:
        rc, _, err = _run(argv, check=False)
        if rc == 0:
            _ok(label)
        else:
            _warn(f"{label}: {err.strip()[:120] or 'failed (continuing)'}")
    _ok("Zero Trust WARP client removed (cloudflared remote support untouched)")
    click.echo("  To also uninstall the package: sudo apt-get remove --purge cloudflare-warp")


@warp.command()
def unregister():
    """Remove the local WARP device registration.

    Deletes ``~/.sddc/warp/`` and its contents. The device remains
    registered with Cloudflare - remove it from the 1.1.1.1 app
    if you want to free the license slot.
    """
    if not WARP_DIR.exists():
        click.echo("No WARP state to remove.")
        return

    _step(f"Removing {WARP_DIR}...")
    shutil.rmtree(WARP_DIR)
    _ok("local WARP registration removed")
    click.echo("  Note: the device still exists in Cloudflare - remove it from")
    click.echo("  the 1.1.1.1 app to free the WARP+ license slot.")
