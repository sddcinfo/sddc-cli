"""nv-monitor wrapper commands for GB10 GPU monitoring."""

import os
import platform
import subprocess

import click

# Shared GB10 defaults (duplicated from gb10.py to avoid circular import)
DEFAULT_HOST = "192.168.1.169"
DEFAULT_USER = "delladmin"
DEFAULT_SSH_KEY = os.path.expanduser("~/.ssh/id_rsa_homeassistant")

SSH_OPTS = [
    "-o",
    "StrictHostKeyChecking=no",
    "-o",
    "UserKnownHostsFile=/dev/null",
    "-o",
    "ConnectTimeout=10",
    "-o",
    "LogLevel=ERROR",
]

NV_MONITOR_REPO = "https://github.com/wentbackward/nv-monitor.git"
INSTALL_DIR = os.path.expanduser("~/tools/nv-monitor")
REMOTE_INSTALL_DIR = "~/tools/nv-monitor"
NV_MONITOR_BIN = os.path.join(INSTALL_DIR, "nv-monitor")


def _is_local():
    """Detect if we're running on the GB10 itself (aarch64 with NVIDIA GPU)."""
    return platform.machine() == "aarch64" and os.path.exists("/dev/nvidia0")


def _ssh_args(host, user, key):
    return ["ssh", *SSH_OPTS, "-i", key, f"{user}@{host}"]


def _run_local(cmd, *, check=True, timeout=300):
    """Run a command locally."""
    result = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode != 0:
        raise click.ClickException(
            f"Command failed (rc={result.returncode}):\n  cmd: {cmd}\n  stderr: {result.stderr.strip()}"
        )
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def _run_remote(host, user, key, cmd, *, check=True, timeout=300):
    """Run a command on the remote host."""
    full_cmd = [*_ssh_args(host, user, key), cmd]
    result = subprocess.run(full_cmd, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode != 0:
        raise click.ClickException(
            f"Remote command failed (rc={result.returncode}):\n  cmd: {cmd}\n  stderr: {result.stderr.strip()}"
        )
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def _run(host, user, key, cmd, **kwargs):
    """Run locally if on the GB10, otherwise SSH."""
    if _is_local():
        return _run_local(cmd, **kwargs)
    return _run_remote(host, user, key, cmd, **kwargs)


def _step(msg):
    click.echo(click.style(f"==> {msg}", fg="cyan"))


def _ok(msg="done"):
    click.echo(click.style(f"    {msg}", fg="green"))


def _common_options(f):
    """Shared --host/--user/--key options for monitor commands."""
    f = click.option("--host", default=DEFAULT_HOST, help="GB10 IP/hostname")(f)
    f = click.option("--user", default=DEFAULT_USER, help="SSH user")(f)
    f = click.option("--key", default=DEFAULT_SSH_KEY, help="SSH private key path")(f)
    return f


@click.group(invoke_without_command=True)
@_common_options
@click.pass_context
def monitor(ctx, host, user, key):
    """GPU/CPU/memory monitor (nv-monitor) for the GB10.

    With no subcommand, launches the interactive TUI.
    """
    if ctx.invoked_subcommand is not None:
        return

    _ensure_installed(host, user, key)
    if _is_local():
        os.execvp(NV_MONITOR_BIN, [NV_MONITOR_BIN])
    else:
        ssh_cmd = [*_ssh_args(host, user, key), "-t", f"{REMOTE_INSTALL_DIR}/nv-monitor"]
        os.execvp("ssh", ssh_cmd)


@monitor.command()
@_common_options
def install(host, user, key):
    """Clone and build nv-monitor on the GB10."""
    local = _is_local()
    where = "locally" if local else f"on {host}"

    _step(f"Installing build dependencies {where}...")
    _run(
        host,
        user,
        key,
        "sudo apt-get update -qq 2>&1 || true && sudo apt-get install -y -qq build-essential libncursesw5-dev git",
        timeout=120,
    )
    _ok()

    _step("Cloning nv-monitor...")
    rc, _, _ = _run(host, user, key, f"test -d {REMOTE_INSTALL_DIR}/.git", check=False)
    if rc == 0:
        _run(host, user, key, f"cd {REMOTE_INSTALL_DIR} && git pull --ff-only", timeout=60)
        _ok("updated")
    else:
        _run(host, user, key, f"mkdir -p ~/tools && git clone {NV_MONITOR_REPO} {REMOTE_INSTALL_DIR}", timeout=120)
        _ok("cloned")

    _step("Building nv-monitor...")
    _run(host, user, key, f"cd {REMOTE_INSTALL_DIR} && make clean && make", timeout=120)
    _ok()

    _step("Verifying...")
    _, out, _ = _run(host, user, key, f"{REMOTE_INSTALL_DIR}/nv-monitor -h 2>&1 | head -1", check=False)
    _ok(out or "built successfully")

    click.echo(click.style("nv-monitor installed!", fg="green", bold=True))


@monitor.command()
@_common_options
@click.option("-o", "--output", default="~/gpu-stats.csv", help="CSV output path")
@click.option("-i", "--interval", default=1000, type=int, help="Sampling interval in ms")
@click.option("--duration", default=None, type=int, help="Stop after N seconds (default: until Ctrl-C)")
def log(host, user, key, output, interval, duration):
    """Run headless CSV logging on the GB10."""
    _ensure_installed(host, user, key)

    cmd = f"{REMOTE_INSTALL_DIR}/nv-monitor -n -l {output} -i {interval}"
    if duration:
        cmd = f"timeout {duration} {cmd}; true"

    _step(f"Logging to {output} (interval={interval}ms)...")
    click.echo("  Press Ctrl-C to stop")

    if _is_local():
        try:
            subprocess.run(cmd, shell=True)
        except KeyboardInterrupt:
            pass
    else:
        ssh_cmd = [*_ssh_args(host, user, key), "-t", cmd]
        try:
            subprocess.run(ssh_cmd)
        except KeyboardInterrupt:
            pass

    _ok("logging stopped")


@monitor.command()
@_common_options
@click.option("-p", "--port", default=9101, type=int, help="Prometheus metrics port")
@click.option("-t", "--token", default=None, help="Bearer token for auth")
def prometheus(host, user, key, port, token):
    """Start the Prometheus metrics exporter on the GB10."""
    _ensure_installed(host, user, key)

    cmd = f"{REMOTE_INSTALL_DIR}/nv-monitor -n -p {port}"
    if token:
        cmd += f" -t {token}"

    _step(f"Starting Prometheus exporter on port {port}...")
    if _is_local():
        click.echo(f"  Metrics at http://localhost:{port}/metrics")
    else:
        click.echo(f"  Metrics at http://{host}:{port}/metrics")
    click.echo("  Press Ctrl-C to stop")

    if _is_local():
        try:
            subprocess.run(cmd, shell=True)
        except KeyboardInterrupt:
            pass
    else:
        ssh_cmd = [*_ssh_args(host, user, key), "-t", cmd]
        try:
            subprocess.run(ssh_cmd)
        except KeyboardInterrupt:
            pass

    _ok("exporter stopped")


@monitor.command()
@_common_options
def update(host, user, key):
    """Pull latest and rebuild nv-monitor on the GB10."""
    _step("Updating nv-monitor...")
    _run(host, user, key, f"cd {REMOTE_INSTALL_DIR} && git pull --ff-only", timeout=60)
    _ok("pulled")

    _step("Rebuilding...")
    _run(host, user, key, f"cd {REMOTE_INSTALL_DIR} && make clean && make", timeout=120)
    _ok("built")

    click.echo(click.style("nv-monitor updated!", fg="green", bold=True))


def _ensure_installed(host, user, key):
    """Check nv-monitor is built; bail if not."""
    if _is_local():
        if not os.path.isfile(NV_MONITOR_BIN) or not os.access(NV_MONITOR_BIN, os.X_OK):
            raise click.ClickException("nv-monitor not found. Run: sddc gb10 monitor install")
    else:
        rc, _, _ = _run_remote(host, user, key, f"test -x {REMOTE_INSTALL_DIR}/nv-monitor", check=False)
        if rc != 0:
            raise click.ClickException("nv-monitor not found on GB10. Run: sddc gb10 monitor install")
