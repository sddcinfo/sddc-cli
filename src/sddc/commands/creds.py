"""Credential management commands: set, show, verify, github-setup."""

import json
import os
import subprocess
import sys

import click

from sddc.creds import (
    CREDENTIAL_KEYS,
    CredsError,
    decrypt_credentials,
    encrypt_credentials,
    find_repo_root,
    get_credential,
)
from sddc.output import SddcError, get_json_mode


def _mask(value: str) -> str:
    """Mask a credential value, showing only first 4 and last 4 chars."""
    if len(value) <= 10:
        return "*" * len(value)
    return value[:4] + "*" * (len(value) - 8) + value[-4:]


@click.group()
def creds():
    """Manage encrypted credentials."""
    pass


@creds.command("set")
@click.pass_context
def set_creds(ctx):
    """Set credentials (prompts for each, encrypts with age)."""
    try:
        repo_root = find_repo_root()
        existing = decrypt_credentials(repo_root)
    except CredsError as e:
        click.echo(f"Warning: {e}", err=True)
        click.echo("Starting with empty credentials.", err=True)
        try:
            repo_root = find_repo_root()
        except CredsError as e2:
            raise SddcError(str(e2)) from e2
        existing = {}

    updated = dict(existing)

    for key, label, hidden in CREDENTIAL_KEYS:
        current = existing.get(key, "")
        if current:
            default_display = _mask(current)
            prompt_text = f"{label} [{default_display}]"
        else:
            prompt_text = label

        value = click.prompt(
            prompt_text,
            default=current if current else None,
            hide_input=hidden,
            show_default=False,
        )
        if value:
            updated[key] = value

    try:
        encrypt_credentials(repo_root, updated)
        click.echo(f"Credentials encrypted to {repo_root / '.credentials.env.age'}")
    except CredsError as e:
        raise SddcError(str(e)) from e


@creds.command("set-from-file")
@click.argument("key")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, resolve_path=True))
@click.pass_context
def set_from_file(ctx, key, path):
    """Set a single credential KEY from a file at PATH (whitespace-trimmed).

    Useful for loading PATs/tokens that were delivered as a file
    without prompting for every other key. Existing credentials are
    preserved; only KEY is added or replaced.
    """
    try:
        repo_root = find_repo_root()
        existing = decrypt_credentials(repo_root)
    except CredsError as e:
        raise SddcError(str(e)) from e

    with open(path, encoding="utf-8") as f:
        value = f.read().strip()
    if not value:
        raise SddcError(f"File {path} is empty after trimming whitespace.")

    updated = dict(existing)
    updated[key] = value

    try:
        encrypt_credentials(repo_root, updated)
    except CredsError as e:
        raise SddcError(str(e)) from e

    click.echo(f"Stored {key} ({len(value)} chars) → {repo_root / '.credentials.env.age'}")


@creds.command()
@click.option("--reveal", is_flag=True, help="Show actual values instead of masked")
@click.pass_context
def show(ctx, reveal):
    """Show decrypted credentials (masked by default)."""
    jm = get_json_mode(ctx)
    try:
        repo_root = find_repo_root()
        creds_data = decrypt_credentials(repo_root)
    except CredsError as e:
        raise SddcError(str(e), json_mode=jm) from e

    if not creds_data:
        click.echo("No credentials found. Use 'sddc creds set' to configure.")
        return

    if jm:
        if reveal:
            click.echo(json.dumps(creds_data, indent=2))
        else:
            masked = {k: _mask(v) for k, v in creds_data.items()}
            click.echo(json.dumps(masked, indent=2))
        return

    key_labels = {k: label for k, label, _ in CREDENTIAL_KEYS}

    for key, value in sorted(creds_data.items()):
        label = key_labels.get(key, key)
        display = value if reveal else _mask(value)
        click.echo(f"  {label:30s} ({key}): {display}")


@creds.command()
@click.pass_context
def verify(ctx):
    """Verify all credentials are working."""
    jm = get_json_mode(ctx)
    try:
        repo_root = find_repo_root()
        creds_data = decrypt_credentials(repo_root)
    except CredsError as e:
        raise SddcError(str(e), json_mode=jm) from e

    results = {}

    # Test GitHub token
    gh_token = creds_data.get("GH_TOKEN", "")
    if gh_token:
        try:
            r = subprocess.run(
                ["gh", "api", "/user", "--jq", ".login"],
                capture_output=True,
                text=True,
                env={**dict(__import__("os").environ), "GH_TOKEN": gh_token},
                timeout=15,
            )
            if r.returncode == 0 and r.stdout.strip():
                results["GitHub"] = f"OK (user: {r.stdout.strip()})"
            else:
                results["GitHub"] = f"FAIL: {r.stderr.strip() or 'unknown error'}"
        except FileNotFoundError:
            results["GitHub"] = "SKIP (gh CLI not installed)"
        except subprocess.TimeoutExpired:
            results["GitHub"] = "FAIL: timeout"
    else:
        results["GitHub"] = "NOT SET"

    # Test Cloudflare credentials
    cf_email = creds_data.get("CLOUDFLARE_EMAIL", "")
    cf_key = creds_data.get("CLOUDFLARE_API_KEY", "")
    cf_account = creds_data.get("CLOUDFLARE_ACCOUNT_ID", "")

    if cf_email and cf_key and cf_account:
        try:
            from sddc.cloudflare import CloudflareClient

            client = CloudflareClient(
                email=cf_email,
                api_key=cf_key,
                account_id=cf_account,
            )
            user_info = client.verify()
            results["Cloudflare"] = f"OK (email: {user_info.get('email', '?')})"
        except Exception as e:
            results["Cloudflare"] = f"FAIL: {e}"
    else:
        missing = []
        if not cf_email:
            missing.append("CLOUDFLARE_EMAIL")
        if not cf_key:
            missing.append("CLOUDFLARE_API_KEY")
        if not cf_account:
            missing.append("CLOUDFLARE_ACCOUNT_ID")
        results["Cloudflare"] = f"NOT SET ({', '.join(missing)})"

    # BMC/Redfish (presence check only)
    redfish_user = creds_data.get("REDFISH_USERNAME", "")
    redfish_pass = creds_data.get("REDFISH_PASSWORD", "")
    if redfish_user and redfish_pass:
        results["BMC/Redfish"] = f"SET (user: {redfish_user})"
    elif redfish_user or redfish_pass:
        missing = "REDFISH_PASSWORD" if redfish_user else "REDFISH_USERNAME"
        results["BMC/Redfish"] = f"PARTIAL ({missing} not set)"
    else:
        results["BMC/Redfish"] = "NOT SET"

    # MikroTik (presence check only)
    if creds_data.get("MIKROTIK_PASSWORD", ""):
        results["MikroTik"] = "SET"
    else:
        results["MikroTik"] = "NOT SET"

    if jm:
        click.echo(json.dumps(results, indent=2))
    else:
        click.echo("Credential verification:")
        for service, status in results.items():
            if status.startswith("OK") or status.startswith("SET"):
                icon = "+"
            elif status.startswith("PARTIAL"):
                icon = "~"
            else:
                icon = "-"
            click.echo(f"  [{icon}] {service:15s} {status}")


_GH_HOSTS = ("github.com", "gist.github.com")


@creds.command("git-credential", hidden=True)
@click.argument("operation")
def git_credential(operation: str) -> None:
    """git credential-helper protocol shim, sourced from the age store.

    The exact analogue of `gh auth git-credential`, but it reads
    GH_TOKEN from the encrypted credential store (env > age) instead of
    needing `gh` to be authenticated or GH_TOKEN exported in the shell.
    This is what lets rsync-fed execution hosts (e.g. the DAP mgmt box)
    do authenticated git over HTTPS without `.envrc`/direnv ever
    running - they only need the age key + .credentials.env.age.

    Only ``get`` produces output (for github.com / gist.github.com);
    ``store``/``erase`` are accepted and ignored (the age store is the
    source of truth, never written from here).
    """
    if operation != "get":
        # Drain stdin so git doesn't see a broken pipe; no-op.
        try:
            sys.stdin.read()
        except OSError:
            pass
        return

    attrs: dict[str, str] = {}
    for line in sys.stdin:
        line = line.strip()
        if not line:
            break
        if "=" in line:
            k, v = line.split("=", 1)
            attrs[k] = v

    host = attrs.get("host", "")
    if attrs.get("protocol", "https") != "https" or not any(host == h for h in _GH_HOSTS):
        return  # not ours - let git try the next helper

    token = get_credential("GH_TOKEN")
    if not token:
        return  # silent: git falls through, surfaces a normal auth error

    # GitHub HTTPS ignores the username for PAT auth; emit the sddcinfo
    # account login for clarity/consistency with CLAUDE.md verification.
    sys.stdout.write(f"protocol={attrs.get('protocol', 'https')}\n")
    sys.stdout.write(f"host={host}\n")
    sys.stdout.write("username=sddcinfo\n")
    sys.stdout.write(f"password={token}\n")


@creds.command("github-setup")
@click.option(
    "--repo",
    default=None,
    help="Repo to wire (default: the sddcinfo repo containing this checkout).",
)
def github_setup(repo: str | None) -> None:
    """Wire repo-local git HTTPS auth to the age-store sddcinfo PAT.

    Idempotent. Verifies GH_TOKEN decrypts and is the sddcinfo account,
    then points the repo-local credential helper at
    ``sddc creds git-credential`` (clearing any inherited
    `gh auth git-credential` helper that needs an interactive `gh`
    login). Repo-LOCAL only - never `git config --global/--system`,
    never `gh auth login` - so the identity-isolation contract holds.
    """
    try:
        repo_root = str(find_repo_root()) if repo is None else repo
    except CredsError as e:
        raise SddcError(str(e)) from e

    token = get_credential("GH_TOKEN")
    if not token:
        raise SddcError(
            "GH_TOKEN not available (env nor age store). On a fresh host ensure "
            "~/.config/sddcinfo/age-key.txt + .credentials.env.age are present."
        )

    env = {**os.environ, "GH_TOKEN": token}
    try:
        r = subprocess.run(
            ["gh", "api", "/user", "--jq", ".login"],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
    except FileNotFoundError as e:
        raise SddcError("gh CLI not installed - cannot verify the PAT identity.") from e
    except subprocess.TimeoutExpired as e:
        raise SddcError("gh api /user timed out verifying the PAT.") from e
    login = r.stdout.strip()
    if r.returncode != 0 or not login:
        raise SddcError(f"PAT verification failed: {r.stderr.strip() or 'unknown error'}")
    if login != "sddcinfo":
        raise SddcError(
            f"Refusing to wire: GH_TOKEN belongs to {login!r}, not 'sddcinfo' "
            "(identity-isolation contract: this repo is sddcinfo-only)."
        )
    click.echo(f"  PAT verified: gh api /user → {login}")

    sddc_bin = os.path.realpath(sys.argv[0])
    helper = f"!{sddc_bin} creds git-credential"

    def git_local(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", repo_root, "config", "--local", *args],
            capture_output=True,
            text=True,
            timeout=15,
        )

    for host in _GH_HOSTS:
        key = f"credential.https://{host}.helper"
        # Reset (mirror .gitconfig.local's empty-first pattern so any
        # inherited helper is cleared), then add ours. Idempotent: a
        # re-run reproduces exactly this two-entry list.
        git_local("--unset-all", key)  # may exit 5 if absent - fine
        git_local("--add", key, "")
        git_local("--add", key, helper)
    click.echo(f"  repo-local credential helper set ({repo_root}): {helper}")

    ls = subprocess.run(
        ["git", "-C", repo_root, "ls-remote", "origin", "-h", "refs/heads/dev"],
        capture_output=True,
        text=True,
        env={**env, "GIT_TERMINAL_PROMPT": "0"},
        timeout=30,
    )
    if ls.returncode != 0:
        raise SddcError(f"Auth still failing after wiring: {ls.stderr.strip()[:300]}")
    head = ls.stdout.split()[0] if ls.stdout.split() else "?"
    click.echo(f"  auth OK: origin dev → {head}")
    click.echo("github-setup complete (repo-local, sddcinfo identity).")
