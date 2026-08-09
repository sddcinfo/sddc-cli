"""Fail-closed validation for ingest payloads produced by the review workflow.

Stdlib-only on purpose (no jsonschema dependency). Beyond shape/enums this
enforces the repo boundary: every finding path and finalized path must be a
relative POSIX path that stays inside the repo root and names a tracked file,
so a malformed (or hostile) payload can never pollute the store with paths the
reporting layer would later read from outside the repo.
"""

from __future__ import annotations

import posixpath
from pathlib import Path

from .model import CATEGORIES, SEVERITY_ORDER

_REQUIRED_TOP = ("repo", "run_id", "reviewed_at", "model", "finalized_paths", "metrics", "findings")
_REQUIRED_FINDING = ("path", "line", "category", "severity", "finding_id", "confidence", "excerpt")


def _bad_rel_path(p: object) -> str:
    """Return the reason a path is unacceptable, or '' if it is fine."""
    if not isinstance(p, str) or not p:
        return "empty or non-string"
    if "\x00" in p:
        return "contains NUL"
    if "\\" in p:
        return "contains backslash (POSIX paths only)"
    if p.startswith("/") or p.startswith("~"):
        return "absolute path"
    norm = posixpath.normpath(p)
    if norm != p:
        return f"not normalized (normalizes to {norm!r})"
    if norm == ".." or norm.startswith("../") or "/../" in norm or norm == ".":
        return "escapes the repo root"
    return ""


def validate_run(payload: object) -> list[str]:
    """Structural validation; returns a list of errors (empty = valid)."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["payload is not a JSON object"]
    for key in _REQUIRED_TOP:
        if key not in payload:
            errors.append(f"missing top-level key {key!r}")
    if errors:
        return errors

    fps = payload["finalized_paths"]
    if not isinstance(fps, list):
        errors.append("finalized_paths is not a list")
    else:
        for i, p in enumerate(fps):
            why = _bad_rel_path(p)
            if why:
                errors.append(f"finalized_paths[{i}] {p!r}: {why}")

    if not isinstance(payload["metrics"], dict):
        errors.append("metrics is not an object")
    if not isinstance(payload["findings"], list):
        errors.append("findings is not a list")
        return errors

    for i, f in enumerate(payload["findings"]):
        where = f"findings[{i}]"
        if not isinstance(f, dict):
            errors.append(f"{where} is not an object")
            continue
        for key in _REQUIRED_FINDING:
            if key not in f:
                errors.append(f"{where} missing {key!r}")
                continue
        why = _bad_rel_path(f.get("path"))
        if why:
            errors.append(f"{where}.path {f.get('path')!r}: {why}")
        line = f.get("line")
        if not isinstance(line, int) or isinstance(line, bool) or line < 1:
            errors.append(f"{where}.line must be an integer >= 1")
        if f.get("category") not in CATEGORIES:
            errors.append(f"{where}.category {f.get('category')!r} not in {sorted(CATEGORIES)}")
        if f.get("severity") not in SEVERITY_ORDER:
            errors.append(f"{where}.severity {f.get('severity')!r} not in {sorted(SEVERITY_ORDER)}")
        conf = f.get("confidence")
        if not isinstance(conf, int) or isinstance(conf, bool) or not 1 <= conf <= 10:
            errors.append(f"{where}.confidence must be an integer 1-10")
        if not isinstance(f.get("finding_id"), str) or not f.get("finding_id", "").strip():
            errors.append(f"{where}.finding_id must be a nonempty string")
        if not isinstance(f.get("excerpt"), str) or not f.get("excerpt", "").strip():
            errors.append(f"{where}.excerpt must be a nonempty verbatim evidence quote")
    return errors


def validate_paths_tracked(payload: dict, root: Path, tracked: set[str]) -> list[str]:
    """Repo-membership check: every path must name a tracked file in ``root``.

    Run after :func:`validate_run` (which guarantees relative, normalized,
    traversal-free paths). The resolve check is belt-and-braces on top of the
    lexical rules, catching symlinked escapes.
    """
    errors: list[str] = []
    rootr = root.resolve()
    seen: set[str] = set()
    paths = list(payload.get("finalized_paths", [])) + [f.get("path", "") for f in payload.get("findings", [])]
    for p in paths:
        if not isinstance(p, str) or p in seen:
            continue
        seen.add(p)
        if p not in tracked:
            errors.append(f"path {p!r} is not a tracked file in {root}")
            continue
        try:
            resolved = (rootr / p).resolve()
        except OSError:
            errors.append(f"path {p!r} cannot be resolved")
            continue
        if not resolved.is_relative_to(rootr):
            errors.append(f"path {p!r} resolves outside the repo root")
    return errors
