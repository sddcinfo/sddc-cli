"""Security engines: dependency-vuln (pip-audit / npm / pnpm) + SAST (ruff-S / semgrep).

Every engine returns an :class:`EngineResult` with an explicit status so the gate
can fail closed on a missing tool. Tools are obtained through a single pinned,
managed launcher (``uvx`` for Python tools, ``corepack`` for JS) with a direct
binary fallback when the launcher is absent; the :func:`preflight` check verifies
the required toolchain before a gate run.

Root discovery is over git-tracked files only (``walk.tracked_files``) so ignored
or local trees (``node_modules``, ``.venv``, ``.claude/worktrees``) are excluded
by construction, with a hardcoded prune deny-list as defence-in-depth.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .. import walk
from .model import EngineResult, SecurityFinding


def _search_path() -> str:
    """PATH augmented with mise shims + the mise-managed uv install dir, so the
    launcher tools resolve even when the (non-interactive) shell PATH omits them.
    Makes tool resolution independent of how the gate host's shell is configured.
    """
    extra: list[str] = []
    home = Path.home()
    shims = home / ".local" / "share" / "mise" / "shims"
    if shims.is_dir():
        extra.append(str(shims))
    for uvdir in sorted((home / ".local" / "share" / "mise" / "installs" / "uv").glob("*/uv-*")):
        extra.append(str(uvdir))
    extra.append(str(home / ".local" / "bin"))
    return os.pathsep.join([*extra, os.environ.get("PATH", "")])


_SEARCH_PATH = _search_path()


def _which(name: str) -> str | None:
    return shutil.which(name, path=_SEARCH_PATH)


# Centrally pinned tool versions (managed-launcher path). One table for the whole
# fleet so every repo + the vendored hook run identical versions.
_PINS = {"pip-audit": "2.7.3", "semgrep": "1.165.0", "pnpm": "9.12.3"}

# Per-tool interpreter overrides for tools that can't run on the host Python.
# Empty: semgrep@1.165.0 runs cleanly on the host 3.14 (verified - a full scan
# with --metrics on exits 0 with clean JSON), so no forced --python is needed.
# Add an entry here only if a future tool genuinely requires a different
# interpreter; resolve_tool() then injects `uvx --python <ver>`.
_TOOL_PYTHON: dict[str, str] = {}

# Paths whose presence under a tracked lockfile dir still means "not the canonical
# package root" (defence-in-depth on top of git-tracked enumeration).
_PRUNE_PARTS = {"node_modules", ".venv", "venv", ".claude", "dist", "build", "__pycache__"}

# ruff flake8-bandit S-code → severity, rated by real gate-worthiness (aligned with
# bandit's own severities). HIGH = genuinely block-new: code exec / eval / pickle /
# shell-injection / SQL injection / hardcoded credentials. Unmapped → medium.
_RUFF_SEVERITY = {
    "S102": "high",
    "S105": "high",
    "S106": "high",
    "S107": "high",
    "S301": "high",
    "S307": "high",
    "S602": "high",
    "S604": "high",
    "S605": "high",
    "S608": "high",
    # real but context-dependent / common in infra code → medium (recorded, not blocking)
    "S302": "medium",
    "S308": "medium",
    "S501": "medium",
    "S324": "medium",
    "S310": "medium",
    "S108": "medium",
    "S601": "medium",
    "S603": "medium",
    # hardening nits that fire on nearly every subprocess call → low
    "S606": "low",
    "S607": "low",
}

# Low-signal S-codes ignored to keep the gate meaningful: S101 (assert - the bulk
# of the noise, and asserts are how tests are written), S110/S112 (try-except-pass)
# and S311 (non-crypto random). Everything else in flake8-bandit stays selected.
_RUFF_IGNORE = "S101,S110,S112,S311"

_SEMGREP_RULES = Path(__file__).resolve().parent / "semgrep_rules"


# Normalize each ecosystem's severity vocabulary onto the shared lattice.
_SEV_ALIASES = {"moderate": "medium", "important": "high", "info": "low", "warning": "medium", "": "unknown"}


def _norm_sev(s: str) -> str:
    s = (s or "").lower()
    return _SEV_ALIASES.get(s, s)


def _rel(path: str, root: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(root.resolve()))
    except ValueError:
        return path


def _run(cmd: list[str], cwd: Path, timeout: int = 300) -> subprocess.CompletedProcess:
    # COREPACK_ENABLE_DOWNLOAD_PROMPT=0 so corepack auto-fetches a pinned pnpm
    # non-interactively (otherwise the audit subprocess hangs on a y/N prompt).
    # MISE_TRUSTED_CONFIG_PATHS: tools resolve through mise shims, and the publish
    # gate runs them inside a throwaway orphan clone under /tmp. mise refuses an
    # untrusted mise.toml there, which halted `uv export` for pip-audit on the two
    # uv-managed repos (autoswe, sddc-cli) and failed the gate as control-unevaluated.
    # Trust the clone dir (prepended to any host value) for this subprocess only;
    # trust-only, so mise still won't auto-install anything.
    trusted = os.pathsep.join(p for p in (str(cwd), os.environ.get("MISE_TRUSTED_CONFIG_PATHS", "")) if p)
    env = {
        **os.environ,
        "PATH": _SEARCH_PATH,
        "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0",
        "MISE_TRUSTED_CONFIG_PATHS": trusted,
    }
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, check=False, env=env)


def resolve_tool(name: str, kind: str) -> list[str] | None:
    """Command prefix for ``name`` via the pinned launcher, else direct, else None."""
    pin = _PINS.get(name)
    if kind == "python" and pin and (uvx := _which("uvx")):
        py = _TOOL_PYTHON.get(name)
        return [uvx, *(("--python", py) if py else ()), f"{name}@{pin}"]
    if kind == "node" and name != "npm" and pin and (corepack := _which("corepack")):
        return [corepack, f"{name}@{pin}"]
    direct = _which(name)
    return [direct] if direct else None


def preflight() -> tuple[bool, str]:
    """Verify the host toolchain needed for a fail-closed gate run is obtainable.

    ruff + at least one of (direct tool | launcher) per required category. Returns
    ``(ok, detail)``; the caller aborts ``host-not-provisioned`` when not ok.
    """
    missing: list[str] = []
    if resolve_tool("ruff", "python") is None:
        missing.append("ruff")
    if resolve_tool("pip-audit", "python") is None:
        missing.append("pip-audit (install pip-audit or `uv`/uvx)")
    if _which("npm") is None and _which("corepack") is None:
        missing.append("npm/corepack (node toolchain)")
    if missing:
        return False, "host-not-provisioned: " + "; ".join(missing)
    return True, "ok"


# ── root discovery (git-tracked only) ──────────────────────────


def _tracked(root: Path) -> list[str]:
    return [f for f in walk.tracked_files(root) if not (set(Path(f).parts) & _PRUNE_PARTS)]


def python_source(root: Path) -> tuple[str, str] | None:
    """Return (kind, relpath) of the Python audit source, or None if not applicable."""
    tracked = set(_tracked(root))
    for name in ("requirements.lock", "uv.lock", "poetry.lock"):
        if name in tracked:
            return (name, name)
    if "pyproject.toml" in tracked:
        return ("pyproject.toml", "pyproject.toml")
    return None


def js_roots(root: Path) -> list[tuple[str, str]]:
    """List of (lockfile_name, dir_rel) for every tracked JS package root."""
    out: list[tuple[str, str]] = []
    for f in _tracked(root):
        name = Path(f).name
        if name in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock"):
            out.append((name, str(Path(f).parent)))
    return out


# ── dependency engines ─────────────────────────────────────────


def scan_deps_python(root: Path) -> EngineResult:
    src = python_source(root)
    if src is None:
        return EngineResult("pip-audit", "not_applicable", detail="no tracked Python project file")
    cmd = resolve_tool("pip-audit", "python")
    if cmd is None:
        return EngineResult("pip-audit", "unavailable", detail="pip-audit not obtainable")
    kind, rel = src
    req = rel
    cleanup: Path | None = None
    if kind in ("pyproject.toml", "uv.lock"):
        uv = _which("uv")
        if uv is None:
            return EngineResult("pip-audit", "unavailable", detail="uv needed to export pyproject/uv.lock")
        export = _run([uv, "export", "--format", "requirements-txt", "--no-emit-project"], root)
        if export.returncode != 0:
            return EngineResult("pip-audit", "error", detail=f"uv export failed: {export.stderr[:200]}")
        tmp = Path(tempfile.mkstemp(prefix="sec-req-", suffix=".txt")[1])
        tmp.write_text(export.stdout)
        req, cleanup = str(tmp), tmp
    try:
        proc = _run([*cmd, "-r", req, "--format", "json", "--vulnerability-service", "osv"], root)
    finally:
        if cleanup is not None:
            cleanup.unlink(missing_ok=True)
    if proc.returncode not in (0, 1):  # pip-audit exits 1 when vulns found
        return EngineResult("pip-audit", "error", detail=proc.stderr[:200] or "pip-audit failed")
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return EngineResult("pip-audit", "error", detail="unparsable pip-audit json")
    findings: list[SecurityFinding] = []
    for dep in data.get("dependencies", []):
        for v in dep.get("vulns", []):
            findings.append(
                SecurityFinding(
                    category="dep",
                    engine="pip-audit",
                    identifier=v.get("id", ""),
                    severity="high",  # pip-audit/osv json lacks reliable severity → conservative
                    path=rel,
                    package=dep.get("name", ""),
                    version=dep.get("version", ""),
                    fixed_version=(v.get("fix_versions") or [""])[0],
                    summary=(v.get("description") or "")[:200],
                )
            )
    return EngineResult("pip-audit", "ran", findings)


def _parse_npm(data: dict, lockdir: str) -> list[SecurityFinding]:
    out: list[SecurityFinding] = []
    for pkg, info in (data.get("vulnerabilities") or {}).items():
        for via in info.get("via", []):
            if not isinstance(via, dict):
                continue
            url = via.get("url", "")
            out.append(
                SecurityFinding(
                    category="dep",
                    engine="npm",
                    identifier=url.rsplit("/", 1)[-1] or via.get("source", ""),
                    severity=_norm_sev(str(via.get("severity", info.get("severity", "unknown")))),
                    path=str(Path(lockdir) / "package-lock.json"),
                    package=via.get("name", pkg),
                    version=str(info.get("range", "")),
                    summary=(via.get("title") or "")[:200],
                )
            )
    return out


def _parse_pnpm(data: dict, lockdir: str) -> list[SecurityFinding]:
    out: list[SecurityFinding] = []
    for adv in (data.get("advisories") or {}).values():
        out.append(
            SecurityFinding(
                category="dep",
                engine="pnpm",
                identifier=str(adv.get("github_advisory_id") or adv.get("id", "")),
                severity=_norm_sev(str(adv.get("severity", "unknown"))),
                path=str(Path(lockdir) / "pnpm-lock.yaml"),
                package=adv.get("module_name", ""),
                version=str(adv.get("vulnerable_versions", "")),
                summary=(adv.get("title") or "")[:200],
            )
        )
    return out


def scan_deps_js(root: Path) -> EngineResult:
    roots = js_roots(root)
    if not roots:
        return EngineResult("npm", "not_applicable", detail="no tracked JS lockfile")
    findings: list[SecurityFinding] = []
    used = "npm"
    for lock, rel in roots:
        d = root / rel
        if lock == "package-lock.json":
            cmd = resolve_tool("npm", "node")
            if cmd is None:
                return EngineResult("npm", "unavailable", detail="npm not obtainable")
            proc = _run([*cmd, "audit", "--json", "--package-lock-only"], d)
            parse = _parse_npm
        elif lock == "pnpm-lock.yaml":
            used = "pnpm"
            cmd = resolve_tool("pnpm", "node")
            if cmd is None:
                return EngineResult("pnpm", "unavailable", detail="pnpm/corepack not obtainable")
            proc = _run([*cmd, "audit", "--json"], d)
            parse = _parse_pnpm
        else:
            continue  # yarn handled in a later pass
        try:
            findings.extend(parse(json.loads(proc.stdout or "{}"), rel))
        except json.JSONDecodeError:
            return EngineResult(used, "error", detail=f"unparsable audit json in {rel}")
    return EngineResult(used, "ran", findings)


# ── SAST engines ───────────────────────────────────────────────


def scan_sast_ruff(root: Path) -> EngineResult:
    cmd = resolve_tool("ruff", "python")
    if cmd is None:
        return EngineResult("ruff", "unavailable", detail="ruff not obtainable")
    proc = _run([*cmd, "check", "--select", "S", "--ignore", _RUFF_IGNORE, "--output-format", "json", "."], root)
    try:
        rows = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return EngineResult("ruff", "error", detail="unparsable ruff json")
    findings = [
        SecurityFinding(
            category="sast",
            engine="ruff",
            identifier=r.get("code", ""),
            severity=_RUFF_SEVERITY.get(r.get("code", ""), "medium"),
            path=_rel(r.get("filename", ""), root),
            line=int((r.get("location") or {}).get("row", 0)),
            summary=(r.get("message") or "")[:200],
        )
        for r in rows
        if r.get("code", "").startswith("S")
    ]
    return EngineResult("ruff", "ran", findings)


def semgrep_required() -> bool:
    """semgrep is a required engine only once its rules are vendored (Phase 2)."""
    return _SEMGREP_RULES.is_dir() and any(_SEMGREP_RULES.glob("*.y*ml"))


def scan_sast_semgrep(root: Path) -> EngineResult:
    if not semgrep_required():
        return EngineResult("semgrep", "not_applicable", detail="no vendored rules yet")
    cmd = resolve_tool("semgrep", "python")
    if cmd is None:
        return EngineResult("semgrep", "unavailable", detail="semgrep not obtainable")
    proc = _run([*cmd, "--config", str(_SEMGREP_RULES), "--json", "--quiet", "."], root, timeout=600)
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return EngineResult("semgrep", "error", detail="unparsable semgrep json")
    findings = [
        SecurityFinding(
            category="sast",
            engine="semgrep",
            identifier=r.get("check_id", ""),
            severity={"ERROR": "high", "WARNING": "medium", "INFO": "low"}.get(
                (r.get("extra") or {}).get("severity", ""), "medium"
            ),
            path=_rel(r.get("path", ""), root),
            line=int((r.get("start") or {}).get("line", 0)),
            summary=((r.get("extra") or {}).get("message") or "")[:200],
        )
        for r in data.get("results", [])
    ]
    return EngineResult("semgrep", "ran", findings)


ALL_ENGINES = (scan_deps_python, scan_deps_js, scan_sast_ruff, scan_sast_semgrep)
