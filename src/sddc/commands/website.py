"""Website management commands: dev, build, deploy, push."""

import json
import os
import subprocess
import time
from pathlib import Path

import click

from sddc.creds import load_credentials_to_env
from sddc.output import get_json_mode

LOCK_DIR = Path.home() / ".sddc" / "deploy-locks"
LOCK_FILE = LOCK_DIR / "website.lock"
LOCK_STALE_SECONDS = 600  # 10 minutes

_website_cfg = None


def _get_website_config():
    """Load website config from cluster-config.json with defaults."""
    global _website_cfg
    if _website_cfg is not None:
        return _website_cfg
    default_dir = str(Path.home() / "sddcinfo" / "repos" / "website")
    default_url = "https://sddc.info"
    try:
        from sddc.config import load_cluster_config

        config = load_cluster_config()
        ws = config.get("website", {})
        _website_cfg = {
            "dir": Path(os.path.expanduser(ws.get("dir", default_dir))),
            "deploy_url": ws.get("deploy_url", default_url),
        }
    except Exception:
        _website_cfg = {
            "dir": Path(default_dir),
            "deploy_url": default_url,
        }
    return _website_cfg


# ── Helpers ──────────────────────────────────────────────────────────────


def _find_website_dir():
    """Find the website directory."""
    cfg_dir = _get_website_config()["dir"]
    if cfg_dir.is_dir():
        return cfg_dir
    cwd = Path.cwd()
    for candidate in [cwd / "repos" / "website", cwd / "website"]:
        if candidate.is_dir():
            return candidate
    return None


def _check_prerequisites(site_dir):
    """Check that node_modules and wrangler are available."""
    if not (site_dir / "package.json").exists():
        raise click.ClickException(f"No package.json in {site_dir}")

    if not (site_dir / "node_modules").is_dir():
        click.echo("node_modules not found, running npm install...")
        result = subprocess.run(
            ["npm", "install"],
            cwd=str(site_dir),
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise click.ClickException(f"npm install failed:\n{result.stderr}")
        click.echo("Dependencies installed.")


def _run(cmd, cwd, stream=False):
    """Run a command, optionally streaming output."""
    if stream:
        result = subprocess.run(cmd, cwd=str(cwd))
        return result.returncode == 0
    else:
        result = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            error = result.stderr.strip() or result.stdout.strip()
            raise click.ClickException(f"Command failed: {' '.join(cmd)}\n{error}")
        return result.stdout


# ── Deploy Lock ──────────────────────────────────────────────────────────


def _acquire_lock():
    """Acquire deploy lock. Raises if already locked."""
    LOCK_DIR.mkdir(parents=True, exist_ok=True)

    if LOCK_FILE.exists():
        try:
            lock_data = json.loads(LOCK_FILE.read_text())
            pid = lock_data.get("pid", 0)
            started = lock_data.get("started", 0)

            try:
                os.kill(pid, 0)
                alive = True
            except OSError, ProcessLookupError:
                alive = False

            if alive and (time.time() - started) < LOCK_STALE_SECONDS:
                raise click.ClickException(
                    f"Deploy already in progress (pid {pid}, "
                    f"started {int(time.time() - started)}s ago). "
                    f"Remove {LOCK_FILE} if stale."
                )

            # Stale lock - clean up
            click.echo(f"Removing stale deploy lock (pid {pid})")
            LOCK_FILE.unlink(missing_ok=True)

        except json.JSONDecodeError, KeyError:
            LOCK_FILE.unlink(missing_ok=True)

    LOCK_FILE.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "started": time.time(),
            }
        )
    )


def _release_lock():
    """Release deploy lock."""
    LOCK_FILE.unlink(missing_ok=True)


# ── Pre-flight Validation ───────────────────────────────────────────────


def _validate_pre_deploy(site_dir):
    """Run pre-flight checks before deployment."""
    errors = []

    result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(site_dir),
        capture_output=True,
        text=True,
    )
    if result.stdout.strip():
        errors.append(f"Working tree not clean ({len(result.stdout.strip().splitlines())} modified files)")

    result = subprocess.run(
        ["git", "branch", "--show-current"],
        cwd=str(site_dir),
        capture_output=True,
        text=True,
    )
    branch = result.stdout.strip()
    if branch != "main":
        errors.append(f"Not on main branch (on '{branch}')")

    if errors:
        msg = "Pre-deploy validation failed:\n" + "\n".join(f"  - {e}" for e in errors)
        raise click.ClickException(msg)


# ── Post-deploy Health Check ─────────────────────────────────────────────


def _health_check(timeout=15):
    """Verify the deployed site responds correctly."""
    import urllib.error
    import urllib.request

    checks = [
        (f"{_get_website_config()['deploy_url']}/", 200, "homepage"),
        (f"{_get_website_config()['deploy_url']}/hardware", 200, "hardware page"),
    ]

    click.echo("Running health checks...")
    deadline = time.time() + timeout
    all_ok = True

    for url, expected_status, label in checks:
        ok = False
        last_error = None

        while time.time() < deadline:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "sddc-cli/health-check"})
                resp = urllib.request.urlopen(req, timeout=5)
                if resp.status == expected_status:
                    ok = True
                    break
                last_error = f"status {resp.status}"
            except urllib.error.HTTPError as e:
                last_error = f"HTTP {e.code}"
            except Exception as e:
                last_error = str(e)

            time.sleep(2)

        if ok:
            click.echo(f"  ✓ {label}")
        else:
            click.echo(f"  ✗ {label} ({last_error})")
            all_ok = False

    if not all_ok:
        click.echo("Warning: Some health checks failed - check site manually")
    else:
        click.echo("All health checks passed")


# ── Cache Purge ──────────────────────────────────────────────────────────


def _purge_cache():
    """Purge Cloudflare cache for the zone."""
    try:
        from sddc.cloudflare import get_cloudflare_client

        client = get_cloudflare_client()
        client.sdk.cache.purge(
            zone_id=client.zone_id,
            purge_everything=True,
        )
        click.echo("Cache purged")
    except Exception as e:
        click.echo(f"Cache purge skipped ({e})")


# ── Core Deploy Logic ────────────────────────────────────────────────────


def _do_deploy(site_dir, skip_build=False):
    """Build, deploy to Cloudflare Workers, purge cache, health check.

    Shared by both `deploy` and `push` commands.
    """
    _check_prerequisites(site_dir)

    # Build
    if not skip_build:
        click.echo("Building website...")
        if not _run(["npm", "run", "build"], cwd=site_dir, stream=True):
            raise click.ClickException("Build failed")

    if not (site_dir / "dist").is_dir():
        raise click.ClickException("No dist/ directory. Run build first.")

    # Deploy
    click.echo("Deploying to Cloudflare Workers...")
    wrangler_config = site_dir / "dist" / "server" / "wrangler.json"
    if wrangler_config.exists():
        _run(["npx", "wrangler", "deploy", "--config", str(wrangler_config)], cwd=site_dir, stream=True)
    else:
        _run(["npx", "wrangler", "deploy"], cwd=site_dir, stream=True)

    # Post-deploy
    _purge_cache()
    _health_check()


# ── Commands ─────────────────────────────────────────────────────────────


@click.group()
def website():
    """Manage sddc.info website."""
    pass


@website.command()
@click.pass_context
def status(ctx):
    """Show website project status."""
    site_dir = _find_website_dir()
    if not site_dir:
        raise click.ClickException(
            "Website directory not found. Clone it:\n  gh repo clone sddcinfo/website repos/website"
        )

    pkg = json.loads((site_dir / "package.json").read_text())
    has_modules = (site_dir / "node_modules").is_dir()
    has_dist = (site_dir / "dist").is_dir()

    data = {
        "path": str(site_dir),
        "name": pkg.get("name", "unknown"),
        "version": pkg.get("version", "unknown"),
        "dependencies_installed": has_modules,
        "built": has_dist,
    }

    if get_json_mode(ctx):
        click.echo(json.dumps(data, indent=2))
    else:
        click.echo(f"Website: {data['name']} v{data['version']}")
        click.echo(f"Path:    {data['path']}")
        click.echo(f"Deps:    {'installed' if has_modules else 'not installed'}")
        click.echo(f"Built:   {'yes' if has_dist else 'no'}")


@website.command()
@click.option("--port", default=4321, help="Dev server port.")
def dev(port):
    """Run local development server."""
    site_dir = _find_website_dir()
    if not site_dir:
        raise click.ClickException("Website directory not found.")

    _check_prerequisites(site_dir)
    click.echo(f"Starting dev server on port {port}...")
    _run(["npx", "astro", "dev", "--port", str(port)], cwd=site_dir, stream=True)


@website.command()
def build():
    """Build the website for production."""
    site_dir = _find_website_dir()
    if not site_dir:
        raise click.ClickException("Website directory not found.")

    _check_prerequisites(site_dir)
    click.echo("Building website...")
    _run(["npm", "run", "build"], cwd=site_dir, stream=True)
    click.echo("Build complete.")


@website.command()
@click.option("--skip-build", is_flag=True, help="Deploy existing build without rebuilding.")
@click.option("--dry-run", is_flag=True, help="Show what would be deployed without deploying.")
def deploy(skip_build, dry_run):
    """Build and deploy website to Cloudflare Workers."""
    site_dir = _find_website_dir()
    if not site_dir:
        raise click.ClickException("Website directory not found.")

    # Auto-load credentials from encrypted store
    load_credentials_to_env()

    # Check Cloudflare credentials
    if not os.environ.get("CLOUDFLARE_API_KEY") and not os.environ.get("CLOUDFLARE_API_TOKEN"):
        raise click.ClickException("No Cloudflare credentials. Run: sddc creds set")

    if dry_run:
        click.echo("Dry run - would deploy to Cloudflare Workers:")
        click.echo(f"  Project: {site_dir / 'wrangler.toml'}")
        click.echo(f"  Assets:  {site_dir / 'dist'}")
        return

    _acquire_lock()
    try:
        _validate_pre_deploy(site_dir)
        _do_deploy(site_dir, skip_build=skip_build)
        click.echo("Deploy complete - sddc.info")
    finally:
        _release_lock()


@website.command()
@click.option("--message", "-m", default=None, help="Commit message.")
def push(message):
    """Commit, push, and deploy website changes."""
    site_dir = _find_website_dir()
    if not site_dir:
        raise click.ClickException("Website directory not found.")

    # Auto-load credentials (needed for deploy step)
    load_credentials_to_env()

    result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(site_dir),
        capture_output=True,
        text=True,
    )
    changes = result.stdout.strip()
    if not changes:
        click.echo("No changes to commit.")
        # Still deploy in case there are unpushed commits
        result = subprocess.run(
            ["git", "log", "origin/main..HEAD", "--oneline"],
            cwd=str(site_dir),
            capture_output=True,
            text=True,
        )
        if not result.stdout.strip():
            click.echo("Nothing to push or deploy.")
            return
        click.echo("Unpushed commits found, pushing and deploying...")
    else:
        # Stage all changes
        subprocess.run(["git", "add", "-A"], cwd=str(site_dir), check=True)

        # Commit
        if not message:
            message = click.prompt("Commit message")
        subprocess.run(
            ["git", "commit", "-m", message],
            cwd=str(site_dir),
            check=True,
        )

    # Push
    click.echo("Pushing to origin...")
    subprocess.run(["git", "push"], cwd=str(site_dir), check=True)

    # Deploy with lock
    _acquire_lock()
    try:
        _do_deploy(site_dir)
        click.echo("Push and deploy complete - sddc.info")
    finally:
        _release_lock()
