"""Data model for the local security tier (deps + SAST).

A ``SecurityFinding`` is the normalized output of any engine (pip-audit, npm/pnpm
audit, ruff-S, semgrep). It mirrors the split-cache discipline of the language
tier: the committed projection carries only enumerated/identity fields, the full
projection adds the public advisory ``summary``. No engine ever captures a raw
source excerpt, so nothing private reaches the committed tier.

An ``EngineResult`` wraps a single engine run with an explicit ``status`` so the
gate can tell "clean" apart from "did not run" (the fail-closed distinction).
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Severity lattice shared across engines. pip-audit/osv + npm/pnpm emit these
# directly; ruff-S maps S-codes onto them (see scanners._RUFF_SEVERITY).
SEVERITY_ORDER = {"critical": 4, "high": 3, "medium": 2, "low": 1, "unknown": 0}

# Engine run outcomes. Only ``ran`` and ``not_applicable`` are non-failures for a
# gate; ``unavailable`` (tool/launcher missing) and ``error`` (crash/unparsable)
# FAIL the gate - a missing control is never a pass.
ENGINE_STATUSES = {"ran", "not_applicable", "unavailable", "error"}

CATEGORIES = {"dep", "sast"}


def meets(severity: str, threshold: str) -> bool:
    """True if ``severity`` is at or above ``threshold`` on the lattice."""
    return SEVERITY_ORDER.get(severity, 0) >= SEVERITY_ORDER.get(threshold, 99)


@dataclass
class SecurityFinding:
    category: str  # one of CATEGORIES (dep | sast)
    engine: str  # pip-audit | npm | pnpm | yarn | ruff | semgrep
    identifier: str  # advisory id (GHSA/CVE/PYSEC) or SAST rule id (S608, taint rule)
    severity: str  # one of SEVERITY_ORDER
    path: str = ""  # source path (sast) or the lockfile/manifest (dep)
    line: int = 0  # source line (sast); 0 for dep
    package: str = ""  # vulnerable package (dep)
    version: str = ""  # installed version (dep)
    fixed_version: str = ""  # first fixed version (dep), if known
    summary: str = ""  # public advisory text - FULL projection only

    def identity(self) -> str:
        """Stable identity for baseline comparison.

        Deliberately excludes ``line`` (shifts on edits) and ``severity`` (can be
        re-rated upstream) so an accepted finding stays accepted across unrelated
        churn. Dep identity is package+advisory; SAST identity is rule+path.
        """
        if self.category == "dep":
            return f"dep|{self.engine}|{self.package}|{self.identifier}"
        return f"sast|{self.engine}|{self.identifier}|{self.path}"

    def committed(self) -> dict:
        return {
            "category": self.category,
            "engine": self.engine,
            "identifier": self.identifier,
            "severity": self.severity,
            "path": self.path,
            "line": self.line,
            "package": self.package,
            "version": self.version,
            "fixed_version": self.fixed_version,
        }

    def full(self) -> dict:
        d = self.committed()
        d["summary"] = self.summary
        return d

    @classmethod
    def from_dict(cls, d: dict) -> SecurityFinding:
        return cls(
            category=d.get("category", ""),
            engine=d.get("engine", ""),
            identifier=d.get("identifier", ""),
            severity=d.get("severity", "unknown"),
            path=d.get("path", ""),
            line=int(d.get("line", 0)),
            package=d.get("package", ""),
            version=d.get("version", ""),
            fixed_version=d.get("fixed_version", ""),
            summary=d.get("summary", ""),
        )


@dataclass
class EngineResult:
    engine: str
    status: str  # one of ENGINE_STATUSES
    findings: list[SecurityFinding] = field(default_factory=list)
    detail: str = ""  # human note (why not_applicable / what failed)

    @property
    def failed_control(self) -> bool:
        """A gate-failing engine state: the control could not be evaluated."""
        return self.status in ("unavailable", "error")


@dataclass
class SecurityReport:
    repo: str
    scanned_at: str
    engines: list[EngineResult] = field(default_factory=list)

    @property
    def findings(self) -> list[SecurityFinding]:
        out: list[SecurityFinding] = []
        for e in self.engines:
            out.extend(e.findings)
        return out

    def committed(self) -> dict:
        return {
            "repo": self.repo,
            "scanned_at": self.scanned_at,
            "engines": [{"engine": e.engine, "status": e.status, "detail": e.detail} for e in self.engines],
            "findings": [f.committed() for f in self.findings],
        }

    def full(self) -> dict:
        d = self.committed()
        d["findings"] = [f.full() for f in self.findings]
        return d
