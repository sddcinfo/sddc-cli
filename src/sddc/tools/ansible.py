"""ansible-playbook CLI wrapper.

Codifies running the repo's provisioning playbooks from `sddc` so
bare-metal agent install (node-exporter) is reproducible and idempotent
- never a manual `ansible-playbook` invocation.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

ANSIBLE_PLAYBOOK_PATH = shutil.which("ansible-playbook") or "/usr/bin/ansible-playbook"


def provisioning_dir() -> Path:
    """provisioning/ lives in the state repo (creds.state_root)."""
    from sddc.creds import state_root

    return state_root() / "provisioning"


def run_playbook(
    playbook: str,
    *,
    inventory: str = "inventory",
    tags: list[str] | None = None,
    limit: str | None = None,
    extra_vars: dict[str, str] | None = None,
    timeout: int = 1800,
    cwd: Path | None = None,
):
    """Run an ansible-playbook from the provisioning dir.

    Returns (success, stdout, stderr). Ansible modules converge
    idempotently, so re-running is safe.
    """
    base = cwd or provisioning_dir()
    args = [ANSIBLE_PLAYBOOK_PATH, "-i", inventory, playbook]
    if tags:
        args += ["--tags", ",".join(tags)]
    if limit:
        args += ["--limit", limit]
    if extra_vars:
        for k, v in extra_vars.items():
            args += ["--extra-vars", f"{k}={v}"]
    try:
        result = subprocess.run(
            args,
            cwd=str(base),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return result.returncode == 0, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return False, "", f"ansible-playbook timed out after {timeout}s"
    except FileNotFoundError:
        return False, "", f"ansible-playbook not found at {ANSIBLE_PLAYBOOK_PATH}"
    except OSError as e:
        return False, "", f"OS error invoking ansible-playbook: {e}"
