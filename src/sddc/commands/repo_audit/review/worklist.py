"""Deterministic hotspot prioritization for the deep-review workflow.

No LLM involved: rank = (1 + log1p(churn)) * criticality * (1 + tier1 finding
density), summed per module. Churn x complexity x criticality predicts a large
share of defects in a small fraction of code, so the deep-dive budget goes to
the top modules and cold code gets a single summary-tier skim. The constant
``1 +`` on the churn term keeps cold-but-critical code (auth that never
changes) from scoring zero.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

from sddc.commands.release import _git

from .. import store as lang_store
from .. import walk

# Paths whose defects hurt the most: auth/secrets/jobs/network/persistence.
_CRITICAL_RE = re.compile(
    r"(auth|secur|cred|secret|crypt|token|sign|sess|remote|tunnel|jobs?[_/.]|net[_/.]|wan|store|ingest)",
    re.IGNORECASE,
)
_COLD_RE = re.compile(r"(^|/)(tests?|docs|examples?|fixtures?)(/|$)", re.IGNORECASE)

# Belt-and-braces on top of walk's own exclusions: the review must never dive
# into the audit caches or the generated wiki, even if walk's rules drift.
_HARD_EXCLUDE_PREFIXES = (".repo-audit/", "docs/wiki/", "wiki-site/")

DEFAULT_MAX_MODULES = 12
_MODULE_DEPTH = 3


def churn_by_file(root: Path, since: str = "18 months ago") -> dict[str, int]:
    """Added+deleted lines per tracked path over recent history."""
    res = _git(root, "log", f"--since={since}", "--numstat", "--format=", check=False)
    churn: dict[str, int] = {}
    for line in res.stdout.splitlines():
        parts = line.strip().split("\t")
        if len(parts) != 3:
            continue
        added, deleted, path = parts
        if added == "-" or deleted == "-":
            continue  # binary
        if "=>" in path:  # rename: "old => new" or "dir/{old => new}/f"
            path = re.sub(r"\{[^}]*=> ?([^}]*)\}", r"\1", path)
            path = path.split("=> ")[-1].strip()
            path = path.replace("//", "/")
        churn[path] = churn.get(path, 0) + int(added) + int(deleted)
    return churn


def criticality(path: str, record: lang_store.FileRecord | None) -> float:
    if record is not None and record.classification == "generated":
        return 0.0
    if _COLD_RE.search(path):
        return 0.3
    weight = 2.0 if _CRITICAL_RE.search(path) else 1.0
    if walk.lang_of(path) not in walk.CODE_LANGS:
        weight *= 0.5  # data/config/docs: reviewable, but never ahead of code
    if record is not None and record.entrypoint_signals:
        weight *= 1.2
    return weight


def finding_density(record: lang_store.FileRecord | None) -> float:
    if record is None:
        return 0.0
    return len(record.findings) + (1.0 if record.classification != "keep" else 0.0)


def module_of(rel: str) -> str:
    parts = Path(rel).parts[:-1]
    return "/".join(parts[:_MODULE_DEPTH]) if parts else "."


def build_worklist(root: Path, name: str, max_modules: int = DEFAULT_MAX_MODULES) -> dict:
    """Rank modules for deep dives; everything else gets summary-tier review."""
    records = lang_store.load(name)
    churn = churn_by_file(root)
    modules: dict[str, dict] = {}
    for rel in walk.auditable_files(root):
        if rel.startswith(_HARD_EXCLUDE_PREFIXES):
            continue
        rec = records.get(rel)
        crit = criticality(rel, rec)
        if crit == 0.0:
            continue
        density = finding_density(rec)
        score = (1.0 + math.log1p(churn.get(rel, 0))) * crit * (1.0 + density)
        entry = {
            "path": rel,
            "churn": churn.get(rel, 0),
            "classification": rec.classification if rec else "",
            "tier1_findings": len(rec.findings) if rec else 0,
            "signals": sorted(rec.entrypoint_signals) if rec else [],
            "score": round(score, 2),
        }
        mod = modules.setdefault(module_of(rel), {"module": module_of(rel), "score": 0.0, "files": []})
        mod["score"] = round(mod["score"] + score, 2)
        mod["files"].append(entry)

    ranked = sorted(modules.values(), key=lambda m: (-m["score"], m["module"]))
    for m in ranked:
        m["files"].sort(key=lambda e: (-e["score"], e["path"]))
    return {
        "repo": name,
        "max_modules": max_modules,
        "deep": ranked[:max_modules],
        "summary": ranked[max_modules:],
    }
