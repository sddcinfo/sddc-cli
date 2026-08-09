"""Pure drift-rule + generator logic for ``sddc repo dependabot``.

No network, no filesystem: every function here takes canned data (a gh
payload, a config string, a list of tracked paths) and returns a verdict or
a rendered artifact, so the rules stay unit-testable in isolation.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

try:
    import yaml as _yaml
except ImportError:  # pragma: no cover - PyYAML is a hard dependency
    _yaml = None


# ── manifest detection ───────────────────────────────────────────────────────


def _dir_of(path: str) -> str:
    """Dependabot ``directory:`` value for a manifest at *path*.

    ``package.json`` -> ``/``; ``frontend/package.json`` -> ``/frontend``.
    """
    head, _, _tail = path.rpartition("/")
    return "/" + head if head else "/"


def detect_manifests(paths: list[str]) -> dict:
    """Classify the dependency manifests present in a tree listing.

    *paths* are repo-relative blob paths (from a GitHub tree call or a local
    ``git ls-files``). ``package.json`` under ``node_modules`` is vendored, not
    a source manifest, so it never counts.
    """
    npm: set[str] = set()
    gomod: set[str] = set()
    has_workflows = has_pyproject = has_requirements = False
    for path in paths:
        if path == "node_modules" or path.startswith("node_modules/") or "/node_modules/" in path:
            continue
        base = path.rsplit("/", 1)[-1]
        if base == "package.json":
            npm.add(_dir_of(path))
        elif base == "go.mod":
            gomod.add(_dir_of(path))
        elif base == "pyproject.toml":
            has_pyproject = True
        elif base.startswith("requirements") and base.endswith(".txt"):
            has_requirements = True
        if path.startswith(".github/workflows/"):
            has_workflows = True
    npm_dirs = sorted(npm)
    gomod_dirs = sorted(gomod)
    has_any = bool(npm_dirs or gomod_dirs or has_pyproject or has_requirements or has_workflows)
    return {
        "npm_dirs": npm_dirs,
        "gomod_dirs": gomod_dirs,
        "has_workflows": has_workflows,
        "has_pyproject": has_pyproject,
        "has_requirements": has_requirements,
        "has_any": has_any,
    }


# ── dependabot.yml parsing (yaml, line-scan fallback) ────────────────────────


def parse_config(text: str) -> list[dict]:
    """Parse a ``.github/dependabot.yml`` into per-entry ecosystem + target.

    Returns a list of ``{"ecosystem", "directory", "target_branch"}``; a missing
    ``target-branch`` is ``None`` (which means "the default branch" to GitHub, so
    the drift rules read it as not-dev). Prefers PyYAML; falls back to a tolerant
    line scan when the file will not parse (malformed / partial).
    """
    if _yaml is not None:
        try:
            doc = _yaml.safe_load(text)
        except Exception:
            doc = None
        if isinstance(doc, dict) and isinstance(doc.get("updates"), list):
            out: list[dict] = []
            for item in doc["updates"]:
                if not isinstance(item, dict):
                    continue
                out.append(
                    {
                        "ecosystem": item.get("package-ecosystem") or "?",
                        "directory": item.get("directory") or "/",
                        "target_branch": item.get("target-branch"),
                    }
                )
            return out
    return _line_scan_config(text)


def _line_scan_config(text: str) -> list[dict]:
    entries: list[dict] = []
    current: dict | None = None

    def _val(line: str) -> str:
        return line.split(":", 1)[1].strip().strip("\"'")

    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("- package-ecosystem:") or line.startswith("-package-ecosystem:"):
            current = {"ecosystem": _val(line), "directory": "/", "target_branch": None}
            entries.append(current)
        elif current is not None and line.startswith("package-ecosystem:"):
            current["ecosystem"] = _val(line)
        elif current is not None and line.startswith("directory:"):
            current["directory"] = _val(line)
        elif current is not None and line.startswith("target-branch:"):
            current["target_branch"] = _val(line)
    return entries


# ── drift-rule evaluation ────────────────────────────────────────────────────

# Machine-readable finding kinds. ``gate`` findings fail the exit code; the rest
# are informational (surfaced, never blocking).
KIND_MISSING_CONFIG = "missing-config"
KIND_WRONG_TARGET = "wrong-target"
KIND_PR_OPEN = "pr-open"
KIND_ALERT_OPEN = "alert-open"
KIND_ALERT_ACCEPTED = "alert-accepted"
KIND_ALERTS_DISABLED = "alerts-disabled"
KIND_MIRROR_CONFIG = "mirror-config"


def _age_days(created_at: str | None, now: datetime) -> int:
    if not created_at:
        return 0
    try:
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return max(0, (now - created).days)


def evaluate_findings(
    status: dict,
    *,
    max_pr_age_days: int,
    accepted_ghsas: set[str],
    now: datetime | None = None,
) -> list[dict]:
    """Apply every drift rule to one repo's collected status.

    *accepted_ghsas* is the set of GHSA ids this repo's committed security
    baseline has accepted (see ``_core.load_accepted_baseline``); an open alert
    matching one is reported as ``alert-accepted`` (informational) rather than
    ``alert-open`` (gate-failing).
    """
    now = now or datetime.now(UTC)
    slug = status["repo"]
    is_private = status["is_private"]
    has_dev = status["has_dev"]
    audited = status["audited_branch"]
    config = status["config"]
    manifests = status["manifests"]
    findings: list[dict] = []

    def _add(kind: str, detail: str, gate: bool) -> None:
        findings.append({"repo": slug, "kind": kind, "detail": detail, "gate": gate})

    # A mirror is recognizable by having NO dev branch, not by being public:
    # sddcinfo.github.io is public but developed directly (real dev branch), so
    # it must be held to the same config standard as the private repos.
    generatable = bool(manifests["npm_dirs"] or manifests["gomod_dirs"])
    if has_dev and generatable and config is None:
        ecos = []
        if manifests["npm_dirs"]:
            ecos.append("npm")
        if manifests["gomod_dirs"]:
            ecos.append("gomod")
        _add(
            KIND_MISSING_CONFIG,
            f"{audited} has {'/'.join(ecos)} manifests but no .github/dependabot.yml",
            gate=True,
        )

    if has_dev and config:
        for entry in config:
            if entry.get("target_branch") != "dev":
                tb = entry.get("target_branch") or "(default branch)"
                _add(
                    KIND_WRONG_TARGET,
                    f"{entry['ecosystem']} @ {entry['directory']} target-branch={tb}, want dev",
                    gate=True,
                )

    if not is_private and not has_dev and config is not None:
        _add(
            KIND_MIRROR_CONFIG,
            "public mirror carries .github/dependabot.yml (no dev branch to target; harmless artifact)",
            gate=False,
        )

    for pr in status["open_prs"]:
        age = _age_days(pr.get("createdAt"), now)
        detail = f"#{pr['number']} {pr.get('title', '')} -> {pr.get('baseRefName', '?')} ({age}d old)"
        _add(KIND_PR_OPEN, detail, gate=age > max_pr_age_days)

    alerts = status["alerts"]
    if alerts is not None:
        for a in alerts:
            ghsa = a.get("ghsa_id") or ""
            head = f"{a.get('severity', '?')} {a.get('package', '?')} {a.get('path', '')}".strip()
            if ghsa and ghsa in accepted_ghsas:
                _add(KIND_ALERT_ACCEPTED, f"{head} {ghsa} (baseline-accepted)", gate=False)
            else:
                _add(KIND_ALERT_OPEN, f"{head} {ghsa}".strip(), gate=True)

    if manifests["has_any"] and not status["vuln_alerts_enabled"]:
        _add(KIND_ALERTS_DISABLED, "dependency manifests present but vulnerability alerts are OFF", gate=True)

    return findings


# ── dependabot.yml generation ────────────────────────────────────────────────

_YAML_HEADER = (
    "# Managed by `sddc repo dependabot ensure`. Do not hand-edit.\n"
    "# Every entry targets dev: main is a release alias rewritten from dev on\n"
    "# publish, so a Dependabot PR opened against main is auto-closed unmerged.\n"
    "# No pip entry: the Python stack is GB10-pinned (torch/vllm), and CVE\n"
    "# exposure is covered by vulnerability alerts, not by version-bump PRs.\n"
    "# All updates in a directory group into one PR (patterns: '*').\n"
)


def _entry(ecosystem: str, directory: str, interval: str) -> str:
    return (
        f'  - package-ecosystem: "{ecosystem}"\n'
        f'    directory: "{directory}"\n'
        f"    schedule:\n"
        f'      interval: "{interval}"\n'
        f'    target-branch: "dev"\n'
        f"    groups:\n"
        f"      all:\n"
        f"        patterns:\n"
        f'          - "*"\n'
    )


def render_dependabot_yaml(npm_dirs: list[str], gomod_dirs: list[str], has_workflows: bool) -> str:
    """Render a deterministic ``.github/dependabot.yml`` for the given manifests.

    npm + gomod bump weekly, GitHub Actions monthly, every ecosystem grouped so a
    directory's bumps arrive as one PR per week/month, not one per package.
    """
    blocks = [_entry("npm", d, "weekly") for d in sorted(npm_dirs)]
    blocks += [_entry("gomod", d, "weekly") for d in sorted(gomod_dirs)]
    if has_workflows:
        blocks.append(_entry("github-actions", "/", "monthly"))
    return _YAML_HEADER + "version: 2\nupdates:\n" + "".join(blocks)


def has_generatable(npm_dirs: list[str], gomod_dirs: list[str], has_workflows: bool) -> bool:
    return bool(npm_dirs or gomod_dirs or has_workflows)


# ── Dependabot PR classification (title, grouped-PR body fallback) ───────────

_LEVEL_RANK = {"patch": 0, "minor": 1, "major": 2}

# Dependabot writes one such line per package into a grouped-PR body
# ("Updates `lodash` from 4.17.20 to 4.17.21").
_BODY_UPDATE_RE = re.compile(r"Updates `[^`]+` from ([^\s`]+) to ([^\s`]+)", re.IGNORECASE)


def _version_tuple(v: str) -> list[int] | None:
    core = v.strip().lstrip("vV").split("+", 1)[0].split("-", 1)[0]
    parts = core.split(".")[:3]
    nums: list[int] = []
    for part in parts:
        if not part.isdigit():
            return None
        nums.append(int(part))
    return nums or None


def _delta_level(old_str: str, new_str: str) -> str | None:
    """Semver delta between two version strings, or None when unparsable."""
    old = _version_tuple(old_str)
    new = _version_tuple(new_str)
    if old is None or new is None:
        return None
    old = (old + [0, 0, 0])[:3]
    new = (new + [0, 0, 0])[:3]
    if old[0] != new[0]:
        return "major"
    if old[1] != new[1]:
        return "minor"
    return "patch"


def parse_title_bump(title: str) -> str | None:
    """Level of a single ``bump X from A to B`` title, or None when unparsable.

    Returning None instead of a conservative "major" lets the caller tell a
    genuine major bump apart from a grouped / odd title, which decides whether
    the grouped-body fallback is worth a PR-body fetch.
    """
    low = (title or "").lower()
    marker = " from "
    if "bump " not in low or marker not in low or " to " not in low:
        return None
    try:
        after_from = low.split(marker, 1)[1]
        old_str, new_str = after_from.split(" to ", 1)
    except IndexError, ValueError:
        return None
    if not old_str.strip() or not new_str.strip():
        return None
    return _delta_level(old_str.strip().split()[0], new_str.strip().split()[0])


def classify_bump(title: str) -> str:
    """Classify a Dependabot PR title as ``major`` / ``minor`` / ``patch``.

    Parses ``bump X from A to B`` (case-insensitive) and compares the semver
    delta. Anything that will not parse (grouped bumps, odd version strings) is
    treated as ``major`` so a conservative default run never auto-merges it.
    """
    return parse_title_bump(title) or "major"


def classify_grouped_body(body: str) -> str:
    """Classify a grouped Dependabot PR from its body's per-package lines.

    A grouped title carries no versions ("Bump the all group in /x with 3
    updates"), which title classification calls major and would hold back
    forever, breaking the steady state ``ensure``'s grouping itself creates. The
    level is the max semver delta across the body's ``Updates `pkg` from A to B``
    lines; no parsable line at all stays ``major`` (conservative, same as an
    unparsable title).
    """
    levels = [
        level
        for m in _BODY_UPDATE_RE.finditer(body or "")
        if (level := _delta_level(m.group(1), m.group(2))) is not None
    ]
    if not levels:
        return "major"
    return max(levels, key=lambda lv: _LEVEL_RANK[lv])
