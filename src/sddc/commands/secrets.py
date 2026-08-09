"""Secret management commands for sddc-cli."""

import os
import re
import sys
from pathlib import Path

import click

from sddc.tools.secrets import (
    SECRETS_FILE,
    _ensure_dir,
    load_secrets,
    save_secrets,
)


@click.group()
def secrets():
    """Manage secrets for sddc-cli."""
    pass


@secrets.command()
def init():
    """Create secrets file with empty structure."""
    if SECRETS_FILE.exists():
        click.echo(f"Secrets file already exists: {SECRETS_FILE}")
        return
    _ensure_dir()
    save_secrets({})
    click.echo(f"Created {SECRETS_FILE} (mode 0600)")


@secrets.command(name="set")
@click.argument("path")
@click.option("--stdin", "from_stdin", is_flag=True, help="Read value from stdin instead of interactive prompt.")
def set_secret(path, from_stdin):
    """Set a secret value. PATH is namespace/key (e.g. k8s/grafana_admin_password)."""
    parts = path.split("/", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise click.ClickException("PATH must be namespace/key (e.g. k8s/grafana_admin_password)")
    namespace, key = parts

    if from_stdin:
        value = sys.stdin.read().strip()
        if not value:
            raise click.ClickException("No value provided on stdin")
    else:
        value = click.prompt(f"Enter value for {namespace}/{key}", hide_input=True, confirmation_prompt=True)

    data = load_secrets()
    if namespace not in data:
        data[namespace] = {}
    data[namespace][key] = value
    save_secrets(data)
    click.echo(f"Set {namespace}/{key}")


@secrets.command(name="list")
def list_secrets():
    """List all stored secrets (values masked)."""
    data = load_secrets()
    if not data:
        click.echo("No secrets stored. Run: sddc secrets set <namespace/key>")
        return
    for namespace, keys in sorted(data.items()):
        for key in sorted(keys):
            click.echo(f"  {namespace}/{key} = ****")


@secrets.command()
@click.option("--path", "scan_path", default=".", help="Directory to scan (default: current directory).")
def audit(scan_path):
    """Scan directory tree for common credential patterns."""
    scan_dir = Path(scan_path).resolve()
    if not scan_dir.is_dir():
        raise click.ClickException(f"Not a directory: {scan_dir}")

    patterns = [
        (re.compile(r'password\s*[=:]\s*["\']?[A-Za-z0-9!@#$%^&*]{6,}', re.I), "hardcoded password"),
        (re.compile(r"VMware1!"), "default VMware password"),
        (re.compile(r"SecurePassword123!"), "default app password"),
        (re.compile(r"proxmox123"), "default Proxmox password"),
        (re.compile(r"install123"), "default installer password"),
        (re.compile(r"REDFISH_AUTH\s*="), "Redfish credentials"),
        (re.compile(r"admin:[A-Za-z0-9!@#$%^&*]{4,}"), "inline auth credentials"),
        (re.compile(r'(?:api[_-]?key|token|secret)\s*[=:]\s*["\']?[A-Za-z0-9_\-]{16,}', re.I), "API key/token"),
    ]

    skip_dirs = {".git", "__pycache__", ".venv", "venv", "node_modules", ".eggs", "build", "dist", ".claude"}
    skip_exts = {".pyc", ".pyo", ".egg", ".whl", ".so", ".o", ".a", ".efi", ".bin", ".iso", ".img", ".xml", ".json.bak"}

    findings = []
    for root, dirs, files in os.walk(scan_dir):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for fname in files:
            fpath = Path(root) / fname
            if fpath.suffix in skip_exts:
                continue
            if fpath.stat().st_size > 1_000_000:
                continue
            try:
                text = fpath.read_text(errors="ignore")
            except OSError, PermissionError:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                for pat, desc in patterns:
                    if pat.search(line):
                        rel = fpath.relative_to(scan_dir)
                        findings.append((str(rel), lineno, desc))
                        break

    if findings:
        click.echo(f"Found {len(findings)} potential secret(s):\n")
        for fpath, lineno, desc in findings:
            click.echo(f"  {fpath}:{lineno} -- {desc}")
    else:
        click.echo("No credential patterns found.")
