"""GB10 bootstrap and management commands."""

import os

import click

from sddc.output import SddcError
from sddc.tools.gb10 import copy_local as _tool_copy_local
from sddc.tools.gb10 import run_local as _tool_run_local
from sddc.tools.gb10 import run_remote as _tool_run_remote
from sddc.tools.gb10 import scp_to as _tool_scp_to

# Connection defaults. host defaults to None → run on THIS machine. Pass
# --remote <host> to SSH into a different GB10 instead.
DEFAULT_USER = "delladmin"
DEFAULT_SSH_KEY = os.path.expanduser("~/.ssh/id_rsa_homeassistant")

# sddcinfo checkout (relative to $HOME on whichever machine we target).
REMOTE_SDDCINFO = "~/sddcinfo"

# Repos to clone, as (github repo under sddcinfo/, local dir under repos/). autosre's
# public repo is hyphen-free; the dev dir stays `auto-sre` (an accepted path alias).
REPOS = [("website", "website"), ("autosre", "auto-sre"), ("meetingscribe", "meetingscribe")]


def _connection_options(f):
    """Shared --remote/--user/--key options. Default is LOCAL execution.

    Mapping --remote → the `host` param keeps every existing
    `_run_remote(host, user, key, ...)` call site unchanged: when host is
    None the wrappers below run the command on THIS machine instead of SSH.
    """
    f = click.option(
        "--remote",
        "host",
        default=None,
        help="SSH into this host instead of running locally (default: local).",
    )(f)
    f = click.option("--user", default=DEFAULT_USER, help="SSH user (only used with --remote).")(f)
    f = click.option("--key", default=DEFAULT_SSH_KEY, help="SSH private key (only used with --remote).")(f)
    return f


def _run_remote(host, user, key, cmd, *, check=True, timeout=300):
    """Run `cmd` locally (host falsy) or via SSH (host set). Click-friendly."""
    try:
        if not host:
            return _tool_run_local(cmd, check=check, timeout=timeout)
        return _tool_run_remote(host, user, key, cmd, check=check, timeout=timeout)
    except SddcError as e:
        raise click.ClickException(str(e))


def _scp_to(host, user, key, local_path, remote_path):
    """Copy `local_path` locally (host falsy) or via SCP (host set)."""
    try:
        if not host:
            _tool_copy_local(local_path, remote_path)
        else:
            _tool_scp_to(host, user, key, local_path, remote_path)
    except SddcError as e:
        raise click.ClickException(str(e))


def _target_desc(host, user) -> str:
    """Human label for the execution target."""
    return "local machine" if not host else f"{user}@{host}"


# Inline bash retry, prepended to remote installer commands that fetch over the
# box's (possibly flaky) uplink so a dropped connection retries instead of
# aborting onboarding.
_RETRY_SH = 'retry(){ n=0; until "$@"; do n=$((n+1)); [ "$n" -ge 5 ] && return 1; sleep $((n*3)); done; }; '


def _step(msg):
    click.echo(click.style(f"==> {msg}", fg="cyan"))


def _ok(msg="done"):
    click.echo(click.style(f"    {msg}", fg="green"))


def _private_auth_arg(gh_token: str) -> str:
    """Process-scoped ``-c http.extraheader`` for cloning/pulling a
    PRIVATE repo without persisting the token.

    ``git -c <k>=<v>`` applies only to that one git process and is NOT
    copied into the cloned repo's ``.git/config`` (the actions/checkout
    pattern). The persisted ``origin`` therefore stays a clean,
    tokenless URL.

    NEVER embed the token in the remote URL
    (``https://x-access-token:TOKEN@github.com/...``): ``git clone``
    writes that verbatim into ``.git/config`` and it lingers there
    forever - that was the root cause of the leaked PAT in
    ``repos/auto-sre``'s origin. Public repos must not use this at all
    (anonymous clone needs no auth)."""
    import base64

    basic = base64.b64encode(f"x-access-token:{gh_token}".encode()).decode()
    # base64 + the fixed https scheme contain no single quotes, so
    # single-quoting is safe for the SSH command string.
    return f"-c 'http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}'"


def _warn(msg):
    click.echo(click.style(f"    WARNING: {msg}", fg="yellow"), err=True)


def _write_remote_settings(host, user, key, remote_home):
    """Generate and SCP settings.local.json for per-machine overrides."""
    import json
    import tempfile

    sddcinfo = f"{remote_home}/sddcinfo"
    # Hooks are in the committed settings.json using git rev-parse (portable).
    # settings.local.json only needs per-machine permission overrides.
    settings = {
        "permissions": {
            "allow": ["Bash(ssh:*)"],
        },
    }

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump(settings, f, indent=2)
        f.write("\n")
        tmp_path = f.name

    try:
        _scp_to(host, user, key, tmp_path, f"{sddcinfo}/.claude/settings.local.json")
    finally:
        os.unlink(tmp_path)


@click.group()
def gb10():
    """NVIDIA GB10 management commands."""
    pass


@gb10.command()
@_connection_options
@click.option("--skip-claude", is_flag=True, help="Skip Claude Code installation")
def bootstrap(host, user, key, skip_claude):
    """Bootstrap the sddcinfo dev environment on this GB10.

    Runs locally by default; pass --remote <host> to set up a different GB10
    over SSH. Sets up: mise, direnv, monorepo clone, age credentials,
    repos/, and Claude Code.
    """
    from sddc.creds import get_credential

    gh_token = get_credential("GH_TOKEN")
    if not gh_token:
        raise click.ClickException("GH_TOKEN not found. Run: sddc creds set")

    age_key_local = os.path.expanduser("~/.config/sddcinfo/age-key.txt")
    if not os.path.isfile(age_key_local):
        raise click.ClickException(f"Age key not found at {age_key_local}")

    # ── Step 1: Connectivity ──────────────────────────────────────────
    _step(f"Checking target ({_target_desc(host, user)})...")
    rc, out, _ = _run_remote(host, user, key, "echo ok && uname -m", check=False)
    if rc != 0:
        target = f"{user}@{host} via SSH" if host else "the local machine"
        raise click.ClickException(f"Cannot reach {target}")
    _ok(f"reachable ({out.splitlines()[-1]})")

    # ── Step 2: System packages ───────────────────────────────────────
    _step("Installing system packages...")
    # Use --allow-releaseinfo-change and ignore repo errors (e.g. expired NVIDIA keys)
    _run_remote(
        host,
        user,
        key,
        _RETRY_SH + "retry sudo apt-get update -qq 2>&1 || true && "
        "retry sudo apt-get install -y -qq curl git unzip build-essential",
        timeout=120,
    )
    _ok()

    # ── Step 2b: Docker group ────────────────────────────────────────
    _step("Ensuring docker group membership...")
    rc, _, _ = _run_remote(host, user, key, "id -nG | grep -qw docker", check=False)
    if rc != 0:
        _run_remote(host, user, key, "sudo usermod -aG docker $USER")
        _ok("added (new SSH sessions will have docker access)")
    else:
        _ok("already in docker group")

    # ── Step 2c: Enable HDMI / display output (nvidia-drm modeset=1) ──
    # NVIDIA's GB10 OEM image ships `nvidia-drm-options-modeset0`, whose
    # sole purpose is to drop a zz-prefixed modprobe.d snippet setting
    # `nvidia-drm modeset=0` - i.e. compute-only mode, HDMI port dark,
    # no DRM connectors exposed. Purge the override package, drop our
    # own modeset=1 snippet, and rebuild initramfs. Effective after the
    # next reboot (or live rmmod/modprobe cycle of the nvidia stack).
    _step("Enabling HDMI display output (nvidia-drm modeset=1)...")
    _run_remote(
        host,
        user,
        key,
        "if dpkg -s nvidia-drm-options-modeset0 >/dev/null 2>&1; then "
        "  sudo DEBIAN_FRONTEND=noninteractive apt-get -y purge nvidia-drm-options-modeset0; "
        "fi && "
        "echo 'options nvidia-drm modeset=1 fbdev=1' | "
        "  sudo tee /etc/modprobe.d/nvidia-drm-kms.conf >/dev/null && "
        "sudo update-initramfs -u",
        timeout=180,
    )
    rc, modeset, _ = _run_remote(
        host, user, key, "cat /sys/module/nvidia_drm/parameters/modeset 2>/dev/null", check=False
    )
    if rc == 0 and modeset.strip() == "Y":
        _ok("modeset=Y now active")
    else:
        _ok("config written - reboot required for modeset=1 to take effect")

    # ── Step 2d: Install kiosk runtime dependencies ──────────────────
    # cage + wlr-randr are tiny Wayland-kiosk userland; chromium runs
    # via the snap channel (Ubuntu's only chromium path on aarch64).
    # All three are idempotent: apt + snap short-circuit when present.
    # The systemd unit + udev rule are dropped by `meeting-scribe
    # kiosk install` after the meeting-scribe install step below.
    _step("Installing HDMI kiosk + remote-desktop runtime packages...")
    _run_remote(
        host,
        user,
        key,
        "sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
        "cage wlr-randr socat jq "
        # Direction-B remote desktop: headless Xvfb + lightweight WM, the
        # GStreamer webrtcbin/NVENC stack, and the system-python bindings
        # the ms-remote daemon imports (gi / Xlib / websockets).
        "xvfb openbox x11-utils "
        "gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad "
        "gstreamer1.0-nice gstreamer1.0-tools "
        "python3-gi gir1.2-gst-plugins-bad-1.0 python3-xlib python3-websockets && "
        "if ! snap list chromium >/dev/null 2>&1; then "
        "  sudo snap install chromium; "
        "fi",
        timeout=300,
    )
    _ok()

    # ── Step 3: Install mise ──────────────────────────────────────────
    _step("Installing mise...")
    rc, _, _ = _run_remote(host, user, key, "command -v mise", check=False)
    if rc != 0:
        _run_remote(
            host,
            user,
            key,
            _RETRY_SH + "retry curl -fsSL https://mise.jdx.dev/install.sh -o /tmp/mise-install.sh && "
            "sh /tmp/mise-install.sh && rm -f /tmp/mise-install.sh",
            timeout=120,
        )
        _ok("installed")
    else:
        _ok("already installed")
    _run_remote(
        host,
        user,
        key,
        "grep -q 'mise activate' ~/.bashrc || "
        "printf '\\n# mise (sddcinfo bootstrap)\\n"
        'eval "$(~/.local/bin/mise activate bash)"\\n\' >> ~/.bashrc',
    )

    # ── Step 4: Install direnv ────────────────────────────────────────
    _step("Installing direnv...")
    rc, _, _ = _run_remote(host, user, key, "command -v direnv", check=False)
    if rc != 0:
        _run_remote(host, user, key, "sudo apt-get install -y -qq direnv", timeout=60)
        _ok("installed")
    else:
        _ok("already installed")
    _run_remote(
        host,
        user,
        key,
        "grep -q 'direnv hook' ~/.bashrc || "
        "printf '\\n# direnv (sddcinfo bootstrap)\\n"
        'eval "$(direnv hook bash)"\\n\' >> ~/.bashrc',
    )

    # ── Step 5: Install GitHub CLI ──────────────────────────────────────
    _step("Installing GitHub CLI...")
    rc, _, _ = _run_remote(host, user, key, "command -v gh", check=False)
    if rc != 0:
        _run_remote(
            host,
            user,
            key,
            _RETRY_SH + "(type -p wget >/dev/null || retry sudo apt-get install -y -qq wget) && "
            "sudo mkdir -p -m 755 /etc/apt/keyrings && "
            "retry wget -qO /tmp/ghcli.gpg https://cli.github.com/packages/githubcli-archive-keyring.gpg && "
            "sudo tee /etc/apt/keyrings/githubcli-archive-keyring.gpg < /tmp/ghcli.gpg > /dev/null && "
            "sudo chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg && "
            'echo "deb [arch=$(dpkg --print-architecture) '
            "signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] "
            'https://cli.github.com/packages stable main" | '
            "sudo tee /etc/apt/sources.list.d/github-cli.list > /dev/null && "
            "retry sudo apt-get update -qq 2>&1 || true && "
            "retry sudo apt-get install -y -qq gh",
            timeout=120,
        )
        _ok("installed")
    else:
        _ok("already installed")

    # ── Step 6: direnvrc use_mise ─────────────────────────────────────
    _step("Configuring direnvrc use_mise...")
    _run_remote(
        host,
        user,
        key,
        "mkdir -p ~/.config/direnv && "
        "(grep -q use_mise ~/.config/direnv/direnvrc 2>/dev/null || "
        "cat >> ~/.config/direnv/direnvrc << 'EOF'\n"
        "\n# mise integration (sddcinfo bootstrap)\n"
        "use_mise() {\n"
        "  direnv_load mise direnv exec\n"
        "}\n"
        "EOF\n"
        ")",
    )
    _ok()

    # ── Step 6: Clone monorepo ────────────────────────────────────────
    _step("Cloning sddcinfo monorepo...")
    rc, _, _ = _run_remote(host, user, key, f"test -d {REMOTE_SDDCINFO}/.git", check=False)
    # sddcinfo/sddcinfo is PRIVATE → auth required, but via an
    # ephemeral header so the token is never written to .git/config.
    auth = _private_auth_arg(gh_token)
    if rc == 0:
        _ok("already cloned - pulling latest")
        _run_remote(host, user, key, f"git -C {REMOTE_SDDCINFO} {auth} pull --ff-only", timeout=60)
    else:
        _run_remote(
            host,
            user,
            key,
            f"git {auth} clone https://github.com/sddcinfo/sddcinfo.git {REMOTE_SDDCINFO}",
            timeout=120,
        )
        _ok("cloned")

    # ── Step 7: Configure git identity ────────────────────────────────
    _step("Configuring git identity...")
    _run_remote(
        host,
        user,
        key,
        f"cd {REMOTE_SDDCINFO} && git config user.name 'sddc.info' && git config user.email 'sddc@sddc.info'",
    )
    _ok()

    # ── Step 8: Copy age key ──────────────────────────────────────────
    _step("Copying age key...")
    _run_remote(host, user, key, "mkdir -p ~/.config/sddcinfo")
    _scp_to(host, user, key, age_key_local, "~/.config/sddcinfo/age-key.txt")
    _run_remote(host, user, key, "chmod 600 ~/.config/sddcinfo/age-key.txt")
    _ok()

    # ── Step 9: Install mise tools ────────────────────────────────────
    _step("Installing mise tools (python, node, age)...")
    _run_remote(
        host,
        user,
        key,
        f'export PATH="$HOME/.local/bin:$PATH" && cd {REMOTE_SDDCINFO} && mise install --yes',
        timeout=600,
    )
    _ok()

    # ── Step 10: Install sddc-cli ─────────────────────────────────────
    _step("Installing sddc-cli...")
    _run_remote(
        host,
        user,
        key,
        f'export PATH="$HOME/.local/bin:$PATH" && '
        f'eval "$(mise activate bash)" && '
        f"cd {REMOTE_SDDCINFO} && "
        f"python3 -m pip install -e sddc-cli/ --quiet",
        timeout=120,
    )
    _ok()

    # ── Step 11: Clone repos/ ─────────────────────────────────────────
    _step("Cloning repos/...")
    _run_remote(host, user, key, f"mkdir -p {REMOTE_SDDCINFO}/repos")
    for repo, local_dir in REPOS:
        rc, _, _ = _run_remote(host, user, key, f"test -d {REMOTE_SDDCINFO}/repos/{local_dir}/.git", check=False)
        # website / autosre / meeting-scribe are PUBLIC - anonymous clone needs
        # NO token. Embedding one was pure over-engineering AND the source of the
        # leaked PAT in the old auto-sre origin. Clean tokenless URL: nothing
        # sensitive ever touches .git/config.
        if rc == 0:
            click.echo(f"    {local_dir}: pulling latest")
            _run_remote(
                host,
                user,
                key,
                f"cd {REMOTE_SDDCINFO}/repos/{local_dir} && git pull --ff-only",
                timeout=60,
                check=False,
            )
        else:
            click.echo(f"    {local_dir}: cloning {repo}")
            _run_remote(
                host,
                user,
                key,
                f"git clone https://github.com/sddcinfo/{repo}.git {REMOTE_SDDCINFO}/repos/{local_dir}",
                timeout=120,
            )
    _ok("all repos ready")

    # ── Step 12: direnv allow ─────────────────────────────────────────
    _step("Allowing direnv...")
    _run_remote(host, user, key, f'export PATH="$HOME/.local/bin:$PATH" && cd {REMOTE_SDDCINFO} && direnv allow')
    _ok()

    # ── Step 12b: Persist HF_TOKEN ────────────────────────────────────
    hf_token = get_credential("HF_TOKEN")
    if hf_token:
        _step("Persisting HF_TOKEN for huggingface-cli...")
        _run_remote(
            host,
            user,
            key,
            f"mkdir -p ~/.cache/huggingface && "
            f"echo '{hf_token}' > ~/.cache/huggingface/token && "
            f"chmod 600 ~/.cache/huggingface/token",
        )
        _ok()
    else:
        _warn("HF_TOKEN not found in credentials - skipping")

    # ── Step 13: Claude Code ──────────────────────────────────────────
    if not skip_claude:
        _step("Installing Claude Code...")
        _run_remote(
            host,
            user,
            key,
            _RETRY_SH + "retry curl -fsSL https://claude.ai/install.sh -o /tmp/claude-install.sh && "
            "bash /tmp/claude-install.sh && rm -f /tmp/claude-install.sh",
            timeout=300,
        )
        _ok()

    # ── Step 14: Gemini CLI ─────────────────────────────────────────────
    _step("Installing Gemini CLI...")
    _run_remote(
        host,
        user,
        key,
        f'export PATH="$HOME/.local/bin:$PATH" && '
        f"cd {REMOTE_SDDCINFO} && "
        f'eval "$(mise activate bash)" && '
        f"npm install -g @google/gemini-cli",
        timeout=120,
    )
    _ok()

    # ── Step 15: Fix hook paths in .claude/settings.local.json ─────────
    _step("Writing Claude settings.local.json with correct paths...")
    # The committed settings.json has hardcoded macOS-style /Users/<user>/sddcinfo paths.
    # settings.local.json is gitignored and overrides with correct local paths.
    _, remote_home, _ = _run_remote(host, user, key, "echo $HOME")
    _write_remote_settings(host, user, key, remote_home)
    _ok()

    # ── Step 15.5: Speakerphone install (idempotent) ──────────────────
    # Renders + enables the meeting-scribe-speakerphone.service unit on
    # the remote GB10 and installs the udev rule for SP325/SP3022.
    # Skipped silently if meeting-scribe isn't installed yet (the
    # speakerphone CLI lives inside that venv).
    _step("Installing speakerphone listener (idempotent)...")
    _run_remote(
        host,
        user,
        key,
        f"cd {REMOTE_SDDCINFO}/repos/meeting-scribe && "
        f".venv/bin/python3 -m meeting_scribe speakerphone install --no-start",
        check=False,
        timeout=60,
    )
    _ok()

    # ── Step 15.6: HDMI kiosk install (idempotent) ────────────────────
    # Drops meeting-scribe-kiosk.service + meeting-scribe-kiosk-hotplug.service
    # under /etc/systemd/system, the 85-meeting-scribe-hdmi-hotplug.rules
    # udev rule under /etc/udev/rules.d/, and the kiosk-runtime symlink
    # at /usr/local/bin/meeting-scribe-kiosk-runtime. Skipped silently
    # if the kiosk CLI sub-command isn't built yet (this lets the
    # bootstrap step survive against an older meeting-scribe snapshot).
    _step("Installing HDMI kiosk service (idempotent)...")
    _run_remote(
        host,
        user,
        key,
        f"cd {REMOTE_SDDCINFO}/repos/meeting-scribe && "
        f".venv/bin/python3 -m meeting_scribe kiosk install --no-start "
        f"|| echo '(kiosk CLI not yet built, skipping)'",
        check=False,
        timeout=60,
    )
    _ok()

    # ── Step 15.7: Remote-desktop install (idempotent) ────────────────
    # Creates the unprivileged ms-remote user + loopback source secret and
    # drops the meeting-scribe-remote-{x,stream} systemd units. Skipped
    # silently against an older meeting-scribe snapshot that lacks the CLI.
    _step("Installing remote-desktop service (idempotent)...")
    _run_remote(
        host,
        user,
        key,
        f"cd {REMOTE_SDDCINFO}/repos/meeting-scribe && "
        f".venv/bin/python3 -m meeting_scribe remote-desktop install --no-start "
        f"|| echo '(remote-desktop CLI not yet built, skipping)'",
        check=False,
        timeout=60,
    )
    _ok()

    # ── Step 16: Verify ──────────────────────────────────────────────
    _step("Verifying setup...")
    _verify_remote(host, user, key)

    click.echo()
    click.echo(click.style("Bootstrap complete!", fg="green", bold=True))
    if host:
        click.echo(f"  SSH:  ssh -i {key} {user}@{host}")
        click.echo("  Then: cd sddcinfo && claude")
    else:
        click.echo("  Run: cd ~/sddcinfo && claude")


@gb10.command()
@_connection_options
def verify(host, user, key):
    """Verify the sddcinfo environment (local by default; --remote <host> for SSH)."""
    _verify_remote(host, user, key)


@gb10.command()
@_connection_options
def sync(host, user, key):
    """Pull latest on all repos (local by default; --remote <host> for SSH)."""
    # No token needed for `git pull` once remotes are configured; the
    # original read of GH_TOKEN was a dead reference left from an
    # earlier HTTPS-clone flow that this command no longer uses.
    _step("Syncing monorepo...")
    _run_remote(host, user, key, f"cd {REMOTE_SDDCINFO} && git pull --ff-only", timeout=60)
    _ok()

    for _repo, local_dir in REPOS:
        _step(f"Syncing repos/{local_dir}...")
        _run_remote(
            host, user, key, f"cd {REMOTE_SDDCINFO}/repos/{local_dir} && git pull --ff-only", timeout=60, check=False
        )
        _ok()

    click.echo(click.style("Sync complete!", fg="green"))


@gb10.command()
@_connection_options
def status(host, user, key):
    """Show GB10 system status (local by default; --remote <host> for SSH)."""
    _step("System info")
    _, out, _ = _run_remote(
        host,
        user,
        key,
        "echo '  Hostname: '$(hostname) && "
        "echo '  Kernel:   '$(uname -r) && "
        "echo '  Arch:     '$(uname -m) && "
        "echo '  Uptime:   '$(uptime -p) && "
        'echo \'  Disk:     \'$(df -h / | tail -1 | awk \'{print $3"/"$2" ("$5" used)"}\') && '
        "echo '  Memory:   '$(free -h | awk '/^Mem:/{print $3\"/\"$2}')",
    )
    click.echo(out)

    _step("GPU")
    rc, out, _ = _run_remote(
        host,
        user,
        key,
        "nvidia-smi --query-gpu=name,memory.total,memory.used,temperature.gpu "
        "--format=csv,noheader,nounits 2>/dev/null",
        check=False,
    )
    if rc == 0:
        click.echo(f"    {out}")
    else:
        _warn("nvidia-smi not available")

    _step("sddcinfo")
    rc, out, _ = _run_remote(host, user, key, f"cd {REMOTE_SDDCINFO} && git log --oneline -1 2>/dev/null", check=False)
    if rc == 0:
        click.echo(f"    Latest commit: {out}")
    else:
        _warn("sddcinfo not found")


@gb10.command()
@click.option("--json", "as_json", is_flag=True, help="Machine-readable verdict.")
def doctor(as_json: bool) -> None:
    """Report GB10 mode + port ownership and judge it against the contract.

    The single read-only artifact that makes a correct splat-mode box (the
    meeting-scribe units intentionally inactive, splatfarm holding :80 / :443)
    read as COHERENT instead of looking broken. Exits non-zero on incoherence
    and prints the fix command for each issue.
    """
    import json as _json

    from sddc.commands import gb10_coherence as coh

    s = coh.gather()
    v = coh.evaluate(s)
    if as_json:
        click.echo(_json.dumps(coh.as_dict(s, v)))
        raise SystemExit(0 if v["coherent"] else 1)

    radio = "splatfarm" if s.radio_claimed else "meeting-scribe"
    click.echo(f"GB10 mode: {v['mode']}   (radio owner: {radio})")
    click.echo("port ownership:")
    admin_ok = s.admin_surface == "gb10-admin"
    click.secho(
        f"  :4443  admin console      {s.admin_surface or '(unreachable)'}"
        f"   {'OK' if admin_ok else 'MISSING (must be up in EVERY mode)'}",
        fg="green" if admin_ok else "red",
    )
    if s.radio_claimed:
        click.echo(f"  :443   splatfarm viewer   (meeting-scribe.service active={s.ms_main_active}, expected False)")
        click.echo(
            f"  :80    splatfarm-captive  active={s.splat_captive_active}   (field AP active={s.splat_ap_active})"
        )
    else:
        click.echo(f"  :443   meeting-scribe     active={s.ms_main_active}")
        click.echo(f"  :80    meeting-scribe-net active={s.ms_net_active}   (splatfarm AP active={s.splat_ap_active})")

    if v["coherent"]:
        click.secho("verdict: COHERENT", fg="green", bold=True)
    else:
        click.secho("verdict: INCOHERENT", fg="red", bold=True)
        for i in v["issues"]:
            click.secho(f"  - {i.detail}", fg="red")
            click.echo(f"      fix: {i.fix}")
    # Advisory warnings print in both verdicts and do not change the exit code.
    for w in v.get("warnings", []):
        click.secho(f"  ! {w.detail}", fg="yellow")
        click.echo(f"      fix: {w.fix}")
    raise SystemExit(0 if v["coherent"] else 1)


@gb10.command("portal-creds")
@click.option(
    "--ssid",
    default="DellEfficiency_Guest",
    show_default=True,
    help="Upstream captive-portal SSID these credentials belong to.",
)
@click.option("--username", help="Portal username (prompted if omitted).")
@click.option(
    "--from-file",
    type=click.Path(exists=True, dir_okay=False),
    help="Read 'Username:'/'Password:' lines from this file instead of prompting.",
)
@click.option("--show", is_flag=True, help="Show whether creds are stored (masked) and exit.")
def portal_creds(ssid, username, from_file, show):
    """Capture + store captive-portal login credentials in the age vault.

    Open guest SSIDs we repeat (e.g. DellEfficiency_Guest / Cisco ISE) gate
    internet behind a web login. This stores ``<SSID>_USERNAME`` /
    ``<SSID>_PASSWORD`` (SCREAMING_SNAKE_CASE) in the encrypted credential
    channel so the upstream portal sign-in can authenticate non-interactively
    at boot. Secrets come from prompt/file - never argv.
    """
    import re as _re
    from pathlib import Path as _Path

    from sddc.creds import CredsError, get_credential, set_credentials

    key = _re.sub(r"[^A-Z0-9]+", "_", ssid.upper()).strip("_")
    ukey, pkey = f"{key}_USERNAME", f"{key}_PASSWORD"

    if show:
        u, p = get_credential(ukey), get_credential(pkey)
        click.echo(f"  SSID: {ssid}")
        click.echo(f"  {ukey}: {'set' if u else 'NOT SET'}")
        click.echo(f"  {pkey}: {f'set ({len(p)} chars)' if p else 'NOT SET'}")
        return

    if from_file:
        u = p = None
        for line in _Path(from_file).read_text(encoding="utf-8").splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            k, v = k.strip().lower(), v.strip()
            if k.startswith("user"):
                u = v
            elif k.startswith("pass"):
                p = v
        if not u or not p:
            raise SddcError(f"{from_file} is missing 'Username:'/'Password:' lines")
    else:
        u = username or click.prompt("Portal username")
        p = click.prompt("Portal password", hide_input=True, confirmation_prompt=True)

    try:
        set_credentials({ukey: u, pkey: p})
    except CredsError as e:
        raise SddcError(str(e)) from e

    click.echo(f"Stored {ukey} + {pkey} ({len(p)}-char password) for SSID {ssid!r} in the age vault.")


def _verify_remote(host, user, key):
    """Run verification checks on the remote."""
    # All commands need mise context, which requires cd to sddcinfo first
    mise_prefix = f'export PATH="$HOME/.local/bin:$PATH" && cd {REMOTE_SDDCINFO} && eval "$(mise activate bash)"'
    checks = [
        ("git", f"cd {REMOTE_SDDCINFO} && git config user.email"),
        ("age key", "test -f ~/.config/sddcinfo/age-key.txt && echo present"),
        ("mise", 'export PATH="$HOME/.local/bin:$PATH" && mise --version 2>&1 | head -1'),
        ("direnv", "direnv --version"),
        ("python", f"{mise_prefix} && python3 --version"),
        ("node", f"{mise_prefix} && node --version"),
        ("age", f"{mise_prefix} && age --version"),
        (
            "gh token",
            f"{mise_prefix} && "
            'eval "$(direnv export bash 2>/dev/null)" && '
            "gh api /user --jq .login 2>/dev/null || echo 'FAIL'",
        ),
        ("hf token", "test -f ~/.cache/huggingface/token && echo present || echo 'not found'"),
        ("sddc-cli", f"{mise_prefix} && sddc --version 2>/dev/null || echo 'not installed'"),
        ("claude", "~/.local/bin/claude --version 2>/dev/null || echo 'not installed'"),
        ("gemini", f"{mise_prefix} && gemini --version 2>/dev/null || echo 'not installed'"),
    ]

    for label, cmd in checks:
        rc, out, _ = _run_remote(host, user, key, cmd, check=False)
        if rc == 0 and out and "FAIL" not in out:
            click.echo(click.style(f"  [+] {label:12s} {out}", fg="green"))
        else:
            click.echo(click.style(f"  [-] {label:12s} {out or 'failed'}", fg="red"))

    for _repo, local_dir in REPOS:
        rc, out, _ = _run_remote(
            host, user, key, f"cd {REMOTE_SDDCINFO}/repos/{local_dir} && git log --oneline -1 2>/dev/null", check=False
        )
        if rc == 0:
            click.echo(click.style(f"  [+] repos/{local_dir:15s} {out}", fg="green"))
        else:
            click.echo(click.style(f"  [-] repos/{local_dir:15s} not found", fg="red"))
