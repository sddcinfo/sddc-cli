#!/usr/bin/env python3
"""Run the sddcinfo check suite.

Single source of truth for both ``.githooks/pre-commit`` (local commit
checks) and ``.github/workflows/ci.yml`` (CI), so the two can never drift:
whatever a developer's commit hook enforces, CI re-enforces -- catching the
case where the hook is bypassed (``git commit --no-verify``) or simply not
installed on someone's machine.

    python3 scripts/run_checks.py --stage commit   # fast: lint + secret-scan
    python3 scripts/run_checks.py --stage ci        # full: + the test suite

Exit code is non-zero if any check fails.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

CYAN, RED, GREEN, RESET = "\033[36m", "\033[31m", "\033[32m", "\033[0m"


def _checks_for(stage: str) -> list[tuple[str, list[str]]]:
    """Return [(label, sddc-argv), ...] for the requested stage.

    ``lint`` runs over the whole repo (it must catch scripts/ as well as
    sddc-cli/) and is enforced in *both* stages -- that parity is the point:
    a lint failure caught by the commit hook is re-caught by CI if the hook
    is bypassed or not installed.

    The secret scan runs at commit time against the working tree (stop secrets
    entering a *new* commit) AND in CI against the diff: the workflow computes an
    event-correct range and exports ``SDDC_SECRET_SCAN_RANGE`` (a git range, or
    ``ALL`` for a first push with no base), which closes the
    ``--no-verify``/web-edit bypass without re-scanning the whole tree on every
    run. The scan's own detection fixtures live under tests/ and are exempt at
    the scan layer, so a changed-files scan never trips on them.
    """
    checks: list[tuple[str, list[str]]] = [
        ("lint (ruff check)", ["lint"]),
        # File-size ceiling: fast + deterministic, so it gates BOTH stages.
        # No allowlist -- any hand-authored code file over the house line limit
        # fails the gate, with no grandfathering of existing offenders.
        ("file-size ceiling (<=1000 lines)", ["repo", "audit", "ceiling"]),
        # Prose hygiene: dashes / decorative emoji / AI-speak / narration
        # comments, deterministic and repo-wide, so new noise can never land.
        ("prose hygiene", ["repo", "audit", "prose"]),
    ]
    if stage == "commit":
        checks.append(("secret-scan (sddc precommit)", ["precommit"]))
    else:  # ci
        checks.append(("tests (pytest)", ["test"]))
        rng = os.environ.get("SDDC_SECRET_SCAN_RANGE", "").strip()
        if rng == "ALL":
            checks.append(("secret-scan (all tracked)", ["precommit", "--include-all-tracked"]))
        elif rng:
            checks.append((f"secret-scan (changed: {rng})", ["precommit", "--changed", rng]))
    return checks


def _sddc() -> str:
    """Resolve the ``sddc`` console script (PATH, then interpreter sibling)."""
    found = shutil.which("sddc")
    if found:
        return found
    sibling = Path(sys.executable).with_name("sddc")
    if sibling.exists():
        return str(sibling)
    sys.exit("error: `sddc` not found -- install it with `pip install -e .[dev,test]` (or run via the project venv).")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=["commit", "ci"], default="commit")
    args = parser.parse_args()

    sddc = _sddc()
    failures: list[str] = []
    for label, argv in _checks_for(args.stage):
        print(f"\n{CYAN}==> {label}{RESET}", flush=True)
        rc = subprocess.run([sddc, *argv], cwd=REPO_ROOT).returncode
        if rc != 0:
            failures.append(label)

    # Admin-console CSS drift: the committed console.css must match a fresh
    # Tailwind v4 build of static/css/src/. Run the pinned-binary install
    # (idempotent) then the byte-compare check. A missing binary is a hard
    # fail here (a machine that authors CSS must be able to rebuild it); the
    # source dir absent just no-ops build_css.
    if (REPO_ROOT / "src/sddc/admin_console/static/css/src/console.css").exists():
        for label, script in (
            ("tailwind CLI present", ["scripts/install_tailwind.py"]),
            ("admin-console CSS up to date", ["scripts/build_css.py", "--mode", "check"]),
        ):
            print(f"\n{CYAN}==> {label}{RESET}", flush=True)
            rc = subprocess.run([sys.executable, *[str(REPO_ROOT / script[0]), *script[1:]]], cwd=REPO_ROOT).returncode
            if rc != 0:
                failures.append(label)

    print()
    if failures:
        print(f"{RED}✗ checks failed: {', '.join(failures)}{RESET}")
        return 1
    print(f"{GREEN}✓ all checks passed{RESET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
