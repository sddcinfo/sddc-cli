"""Dependency version-freshness audit: are our pins behind the latest release?

``sddc repo audit deps`` enumerates the version pins in a repo and asks the
upstream registry whether anything newer exists, so a frozen pin can never rot
silently behind latest (the recurring "we're not on the newest version" gap that
``pip-audit`` only catches once a CVE lands).

What it reads
-------------
- ``pyproject.toml`` ``[project.dependencies]`` + ``[project.optional-dependencies]``
  exact (``==``) pins.
- ``requirements.lock`` ``name==version`` pins.
- ``containers/**/Dockerfile`` ``pip install name==version`` pins (where the
  vLLM / transformers / torch model-stack pins live).
- ``mise.toml`` ``[tools]`` versions.

What it looks up
----------------
- PyPI (``https://pypi.org/pypi/<name>/json``) for Python packages.
- ``mise latest <tool>`` for mise-managed tools.

Holds
-----
A pin we deliberately cannot move yet is recorded in
``.repo-audit/deps-holds.toml`` with a reason and the latest version known at the
time of review::

    [holds.transformers]
    reason = "qwen-tts 0.1.1 requires transformers==4.57.3; blocks >=5"
    reviewed_latest = "5.1.0"

A held pin is NOT a failure for merely being behind. BUT the tool still reports
the true latest and ESCALATES to ``held_stale`` the moment a release newer than
``reviewed_latest`` appears, so the hold resurfaces for review whenever upstream
moves again (the explicit ask: a newer version always re-flags). Bump
``reviewed_latest`` once you have re-evaluated the hold.

Exit code is non-zero when anything is ``behind`` or ``held_stale`` so this can
gate CI / a scheduled run (network-bound, so not a per-commit hook).
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

try:
    from packaging.version import InvalidVersion, Version

    def _vparse(s: str):
        return Version(s)

    def _vless(a: str, b: str) -> bool:
        """True if version ``a`` is strictly older than ``b``."""
        try:
            return _vparse(a) < _vparse(b)
        except InvalidVersion:
            return a != b and a < b
except ModuleNotFoundError:  # pragma: no cover - packaging is ubiquitous

    def _vless(a: str, b: str) -> bool:
        def _t(s: str):
            return [int(p) if p.isdigit() else p for p in re.split(r"[.\-+]", s)]

        try:
            return _t(a) < _t(b)
        except TypeError:
            return a != b and a < b


HOLDS_REL = ".repo-audit/deps-holds.toml"
_PYPI = "https://pypi.org/pypi/{name}/json"
# Dockerfile ``pip install`` pin, e.g. ``pyannote.audio==4.0.4`` or ``torch==2.11.0``.
# The version group ends on an alphanumeric so a trailing ``.`` / ``,`` from the
# surrounding line (``...==4.57.3.`` continuations) is not captured.
_PIP_PIN = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([0-9][A-Za-z0-9._+!-]*[A-Za-z0-9])")


@dataclass
class Pin:
    name: str
    current: str
    ecosystem: str  # "pypi" | "mise"
    source: str  # short file label


@dataclass
class Finding:
    name: str
    current: str
    latest: str | None
    status: str  # current | behind | held | held_stale | unknown
    source: str
    reason: str = ""


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


# ── pin enumeration ────────────────────────────────────────────────


def _pins_from_pyproject(root: Path) -> list[Pin]:
    f = root / "pyproject.toml"
    if not f.is_file():
        return []
    data = tomllib.loads(f.read_text())
    proj = data.get("project", {})
    specs: list[str] = list(proj.get("dependencies", []))
    for extra in (proj.get("optional-dependencies", {}) or {}).values():
        specs.extend(extra)
    pins: list[Pin] = []
    for spec in specs:
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*([^\s;]+)$", spec.strip())
        if m:
            pins.append(Pin(m.group(1), m.group(2), "pypi", "pyproject.toml"))
    return pins


def _pins_from_lock(root: Path) -> list[Pin]:
    f = root / "requirements.lock"
    if not f.is_file():
        return []
    pins: list[Pin] = []
    for line in f.read_text().splitlines():
        line = line.strip()
        if line.startswith("#") or "==" not in line:
            continue
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)$", line)
        if m:
            pins.append(Pin(m.group(1), m.group(2), "pypi", "requirements.lock"))
    return pins


def _pins_from_dockerfiles(root: Path) -> list[Pin]:
    pins: list[Pin] = []
    for df in sorted((root / "containers").rglob("Dockerfile")) if (root / "containers").is_dir() else []:
        rel = df.relative_to(root).as_posix()
        for name, ver in _PIP_PIN.findall(df.read_text()):
            pins.append(Pin(name, ver, "pypi", rel))
    return pins


def _pins_from_mise(root: Path) -> list[Pin]:
    f = root / "mise.toml"
    if not f.is_file():
        return []
    data = tomllib.loads(f.read_text())
    pins: list[Pin] = []
    for tool, ver in (data.get("tools", {}) or {}).items():
        v = ver if isinstance(ver, str) else (ver.get("version") if isinstance(ver, dict) else None)
        if v and v not in ("latest", "system"):
            pins.append(Pin(tool, v, "mise", "mise.toml"))
    return pins


def enumerate_pins(root: Path) -> list[Pin]:
    """All version pins in ``root``, deduped to the tightest (lock wins over
    pyproject floor) per (ecosystem, normalized-name)."""
    raw = _pins_from_pyproject(root) + _pins_from_lock(root) + _pins_from_dockerfiles(root) + _pins_from_mise(root)
    by_key: dict[tuple[str, str], Pin] = {}
    for p in raw:
        key = (p.ecosystem, _norm(p.name))
        # Keep the first seen; pyproject is enumerated before lock so a direct
        # dep keeps its declared source label, which is the more actionable one.
        by_key.setdefault(key, p)
    return sorted(by_key.values(), key=lambda p: (p.ecosystem, _norm(p.name)))


# ── latest lookup ──────────────────────────────────────────────────


def _pypi_latest(name: str, timeout: float = 8.0) -> str | None:
    try:
        with urllib.request.urlopen(_PYPI.format(name=name), timeout=timeout) as r:
            data = json.loads(r.read().decode())
    except urllib.error.URLError, TimeoutError, ValueError, OSError:
        return None
    releases = data.get("releases", {})
    stable = [
        v
        for v, files in releases.items()
        if files and not any(f.get("yanked") for f in files) and not re.search(r"[abc]|rc|dev|pre", v, re.IGNORECASE)
    ]
    if not stable:
        return data.get("info", {}).get("version")
    return max(stable, key=lambda v: _SortKey(v))


class _SortKey:
    def __init__(self, v: str) -> None:
        self.v = v

    def __lt__(self, other: _SortKey) -> bool:
        return _vless(self.v, other.v)


def _mise_latest(tool: str, timeout: float = 15.0) -> str | None:
    try:
        out = subprocess.run(
            ["mise", "latest", tool],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError, subprocess.TimeoutExpired:
        return None
    v = out.stdout.strip()
    return v or None


# ── holds + evaluation ─────────────────────────────────────────────


def load_holds(root: Path) -> dict[str, dict]:
    f = root / HOLDS_REL
    if not f.is_file():
        return {}
    data = tomllib.loads(f.read_text())
    return {_norm(k): v for k, v in (data.get("holds", {}) or {}).items()}


def evaluate(root: Path, *, offline: bool = False) -> list[Finding]:
    pins = enumerate_pins(root)
    holds = load_holds(root)
    findings: list[Finding] = []
    for pin in pins:
        if offline:
            latest = None
        elif pin.ecosystem == "pypi":
            latest = _pypi_latest(pin.name)
        else:
            latest = _mise_latest(pin.name)
        hold = holds.get(_norm(pin.name))
        findings.append(_classify(pin, latest, hold))
    return findings


def _classify(pin: Pin, latest: str | None, hold: dict | None) -> Finding:
    if latest is None:
        return Finding(pin.name, pin.current, None, "unknown", pin.source)
    behind = _vless(pin.current, latest)
    if hold is not None:
        reviewed = str(hold.get("reviewed_latest", pin.current))
        reason = str(hold.get("reason", ""))
        if _vless(reviewed, latest):
            return Finding(pin.name, pin.current, latest, "held_stale", pin.source, reason)
        return Finding(pin.name, pin.current, latest, "held", pin.source, reason)
    return Finding(pin.name, pin.current, latest, "behind" if behind else "current", pin.source)


# status -> whether it fails the gate
_FAIL = {"behind", "held_stale"}


def gate_failed(findings: list[Finding]) -> bool:
    return any(f.status in _FAIL for f in findings)
