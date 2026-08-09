"""Persistence for deep-review findings (mirrors the security tier's split cache).

Committed ``.repo-audit/<repo>.review.json`` carries enumerated/identity fields
only; the gitignored ``~/.sddc/repo-audit/<repo>.review.full.json`` adds the
prose (title, evidence excerpt, rationale, verifier reason) for local
rendering. Git history of the committed file is the longitudinal review record.
"""

from __future__ import annotations

import json

from .. import store as lang_store
from ..security.naming import canonical_repo_name
from .model import ReviewFinding, ReviewRun

# How many run summaries the store keeps (bounds committed-file growth).
RUNS_KEPT = 20


def committed_path(repo: str):
    return lang_store.committed_dir() / f"{canonical_repo_name(repo)}.review.json"


def full_path(repo: str):
    return lang_store.full_cache_dir() / f"{canonical_repo_name(repo)}.review.full.json"


def load(repo: str) -> dict | None:
    """Load the richest available tier (full cache preferred for prose)."""
    fp = full_path(repo)
    if not fp.exists():
        fp = committed_path(repo)
    if not fp.exists():
        return None
    return json.loads(fp.read_text(encoding="utf-8"))


def findings_of(doc: dict | None) -> list[ReviewFinding]:
    if not doc:
        return []
    return [ReviewFinding.from_dict(d) for d in doc.get("findings", [])]


def merge_run(existing: dict | None, run: ReviewRun) -> tuple[dict, dict, dict]:
    """Merge a run into the store; returns ``(committed_doc, full_doc, stats)``.

    Replacement semantics apply ONLY to ``run.finalized_paths``: on those files
    every candidate was adjudicated this run, so a prior identity that was not
    re-reported is resolved (or was refuted) and is dropped. On every other
    path the merge is additive: re-reported identities update in place, prior
    findings survive. This keeps sharded and partial reruns from erasing
    findings that were merely deferred or outside a summary-tier skim.
    """
    prior = findings_of(existing)
    finalized = set(run.finalized_paths)
    new_by_id = {f.identity(): f for f in run.findings}
    prior_ids = {f.identity() for f in prior}

    kept: list[ReviewFinding] = []
    resolved: list[ReviewFinding] = []
    for f in prior:
        if f.identity() in new_by_id:
            continue  # superseded by this run's record
        if f.path in finalized:
            resolved.append(f)
        else:
            kept.append(f)

    merged = sorted(kept + list(new_by_id.values()), key=lambda f: (f.path, f.finding_id))

    # A new identity sharing (path, category, symbol) with a just-resolved one
    # is usually the same issue under a rephrased finding_id; surface it so the
    # operator can re-accept the baseline knowingly instead of silently.
    resolved_keys = {(f.path, f.category, f.symbol) for f in resolved}
    renames = sorted(
        f.identity()
        for f in run.findings
        if f.identity() not in prior_ids and (f.path, f.category, f.symbol) in resolved_keys
    )

    runs = list((existing or {}).get("runs", []))
    runs.append(run.summary())
    runs = runs[-RUNS_KEPT:]

    base = {
        "repo": canonical_repo_name(run.repo),
        "reviewed_at": run.reviewed_at,
        "model": run.model,
        "runs": runs,
    }
    committed_doc = {**base, "findings": [f.committed() for f in merged]}
    full_doc = {**base, "findings": [f.full() for f in merged]}
    stats = {
        "added": len([i for i in new_by_id if i not in prior_ids]),
        "updated": len([i for i in new_by_id if i in prior_ids]),
        "resolved": len(resolved),
        "kept": len(kept),
        "total": len(merged),
        "possible_renames": renames,
    }
    return committed_doc, full_doc, stats


def save(repo: str, committed_doc: dict, full_doc: dict) -> None:
    lang_store.assert_no_prose(committed_doc)
    lang_store.committed_dir().mkdir(parents=True, exist_ok=True)
    lang_store.full_cache_dir().mkdir(parents=True, exist_ok=True)
    committed_path(repo).write_text(json.dumps(committed_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    full_path(repo).write_text(json.dumps(full_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
