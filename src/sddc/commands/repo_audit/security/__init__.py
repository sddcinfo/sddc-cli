"""Local security tier for the repo audit: dependency-vuln + SAST scanning.

Replicates GitHub's Dependabot (pip-audit / npm / pnpm) + CodeQL (ruff-S +
semgrep) locally, on the repo where fixes land. ``run_security`` orchestrates the
engines into a :class:`SecurityReport`; the gate (``report.gate``) is fail-closed
and regression-vs-baseline.
"""

from __future__ import annotations

import time
from pathlib import Path

from . import baseline, report, scanners, store
from .model import EngineResult, SecurityFinding, SecurityReport

_ENGINES = {
    "deps": (scanners.scan_deps_python, scanners.scan_deps_js),
    "sast": (scanners.scan_sast_ruff, scanners.scan_sast_semgrep),
}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def run_security(root: Path, name: str, *, engines: list[str] | None = None) -> SecurityReport:
    """Run the selected engine categories (default all) over ``root``."""
    cats = engines or list(_ENGINES)
    results: list[EngineResult] = []
    for cat in cats:
        for fn in _ENGINES.get(cat, ()):
            results.append(fn(root))
    return SecurityReport(repo=name, scanned_at=_now(), engines=results)


__all__ = [
    "run_security",
    "report",
    "store",
    "baseline",
    "scanners",
    "SecurityReport",
    "SecurityFinding",
    "EngineResult",
]
