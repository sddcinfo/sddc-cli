"""``sddc gb10 ensure-lifeline`` - stand up the operator lifeline FIRST.

So that if the rest of an install needs troubleshooting, the access path already
exists before the heavy steps (image import, helm, the multi-GB model pre-cache):

  1. the :4443 admin console (hard priority; user-level, no root, fast),
  2. cloudflared (best-effort, bounded so an offline/DNS-broken boot can't stall),
  3. the remote-support bootstrap (best-effort, idempotent + preserve-active).

Every step is wrapped: a failure in the best-effort parts (2, 3) never blocks the
console or the caller. This is the single source of truth for the lifeline, called
early by ``gb10 onboard`` and by the dev ``bootstrap.sh`` (replacing its inline
block). It does NOT make a box the admin device - that is the operator's explicit
``sddc remote admin init`` on the one control box.
"""

from __future__ import annotations

import shutil
import subprocess

import click

from sddc.commands.gb10 import gb10

# Cloudflare apt repo bits (same source as the dev bootstrap), run with a short
# bounded timeout so a broken uplink cannot wedge first boot.
_CF_GPG_URL = "https://pkg.cloudflare.com/cloudflare-main.gpg"
_CF_KEYRING = "/usr/share/keyrings/cloudflare-main.gpg"
_CF_LIST = "/etc/apt/sources.list.d/cloudflared.list"


def _sh(cmd: str, *, timeout: int) -> bool:
    """Run a shell pipeline; True on success, False on failure/timeout (never raises)."""
    try:
        r = subprocess.run(["bash", "-c", cmd], timeout=timeout, check=False)
        return r.returncode == 0
    except subprocess.SubprocessError, OSError:
        return False


def _cloudflared_supports_token_file() -> bool:
    """True if the installed cloudflared accepts `tunnel run --token-file`.

    The connector unit launches `cloudflared tunnel run --token-file <f>`. A
    cloudflared older than that flag (pre-2023.8) exits immediately, which the
    unit's Restart=always turns into a crashloop the sshd fix can't touch. We
    therefore verify the flag exists, not just that the binary is present.
    """
    cf = shutil.which("cloudflared")
    if not cf:
        return False
    try:
        r = subprocess.run([cf, "tunnel", "run", "--help"], capture_output=True, text=True, timeout=15, check=False)
    except subprocess.SubprocessError, OSError:
        return False
    return "--token-file" in (r.stdout + r.stderr)


def _ensure_cloudflared() -> bool:
    if shutil.which("cloudflared") and _cloudflared_supports_token_file():
        click.echo(f"  cloudflared present + supports --token-file: {shutil.which('cloudflared')}")
        return True
    if shutil.which("cloudflared"):
        click.secho("  cloudflared is too old for --token-file; upgrading ...", fg="yellow")
    click.echo("  installing cloudflared (pkg.cloudflare.com, bounded) ...")
    ok = (
        _sh("sudo -n mkdir -p --mode=0755 /usr/share/keyrings", timeout=20)
        and _sh(f"curl -fsSL --max-time 30 {_CF_GPG_URL} | sudo -n tee {_CF_KEYRING} >/dev/null", timeout=40)
        and _sh(
            f'echo "deb [signed-by={_CF_KEYRING}] https://pkg.cloudflare.com/cloudflared '
            f'$(lsb_release -cs 2>/dev/null || echo bookworm) main" | sudo -n tee {_CF_LIST} >/dev/null',
            timeout=20,
        )
        and _sh("sudo -n apt-get update -qq", timeout=90)
        and _sh("sudo -n apt-get install -y cloudflared", timeout=120)
    )
    if not ok:
        click.secho("  WARNING: cloudflared install failed (offline?); install it later + re-run.", fg="yellow")
    return ok


@gb10.command("ensure-lifeline")
@click.option("--no-cloudflared", is_flag=True, help="Skip the cloudflared install (console + bootstrap only).")
def ensure_lifeline(no_cloudflared: bool) -> None:
    """Stand up the :4443 console + remote-support lifeline before the heavy steps."""
    sddc = shutil.which("sddc") or "sddc"

    # 1. :4443 admin console FIRST - the hard priority. Best-effort here too so
    #    the caller (onboard) is never aborted, but its result drives the exit.
    click.secho("[lifeline 1/3] :4443 admin console (priority)", bold=True)
    console_ok = _sh(f"{sddc} gb10 admin install -q", timeout=300)
    if not console_ok:
        click.secho("  WARNING: `sddc gb10 admin install` reported an error.", fg="yellow")

    # 2. cloudflared - best-effort, bounded.
    if not no_cloudflared:
        click.secho("[lifeline 2/3] cloudflared", bold=True)
        _ensure_cloudflared()

    # 3. remote-support bootstrap - best-effort (role-aware, preserve-active).
    click.secho("[lifeline 3/3] remote-support bootstrap", bold=True)
    if not _sh(f"{sddc} remote bootstrap", timeout=300):
        click.secho("  (remote bootstrap: nothing to converge / needs a manual step)", fg="yellow")

    # The console is the must-have; verify it actually answers before claiming ok.
    healthy = _sh("curl -sk --max-time 4 https://127.0.0.1:4443/healthz >/dev/null", timeout=8)
    if console_ok and healthy:
        click.secho("lifeline ready: :4443 up; remote support reconciled (best-effort).", fg="green", bold=True)
    else:
        click.secho("lifeline degraded: :4443 console did not come up cleanly - investigate.", fg="red")
        raise SystemExit(1)
