"""Per-repo accepted-findings baseline for regression-only gating.

The committed baseline ``.repo-audit/<repo>.security.baseline.json`` records the
set of finding *identities* (see ``SecurityFinding.identity``) the team has
explicitly acknowledged. Gate mode blocks only findings whose identity is absent
from the baseline, so an existing HIGH+ backlog never freezes publishing while
anything NEW is still caught.
"""

from __future__ import annotations

import json

from .. import store as lang_store
from .model import SecurityFinding
from .naming import canonical_repo_name


def baseline_path(repo: str):
    # Canonical key so a source-side scan (local dir name) and the publish gate
    # (public slug) resolve the SAME baseline file.
    return lang_store.committed_dir() / f"{canonical_repo_name(repo)}.security.baseline.json"


def load_baseline(repo: str) -> set[str]:
    fp = baseline_path(repo)
    if not fp.exists():
        return set()
    data = json.loads(fp.read_text(encoding="utf-8"))
    return set(data.get("identities", []))


def _write_identities(repo: str, identities: set[str], accepted_at: str) -> set[str]:
    fp = baseline_path(repo)
    fp.parent.mkdir(parents=True, exist_ok=True)
    payload = {"repo": canonical_repo_name(repo), "accepted_at": accepted_at, "identities": sorted(identities)}
    lang_store.assert_no_prose(payload)
    fp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return set(identities)


def save_baseline(repo: str, findings: list[SecurityFinding], scanned_at: str) -> set[str]:
    return _write_identities(repo, {f.identity() for f in findings}, scanned_at)


def prune_stale(repo: str, stale: set[str], accepted_at: str) -> set[str]:
    """Drop ``stale`` identities from the accepted baseline, keep everything else.

    Unlike ``save_baseline`` (which snapshots the whole live finding set and so
    would also silently accept any NEW finding), this only subtracts: the result
    is ``baseline - stale``. Safe to run without re-vetting the live findings,
    because removing a suppression that matches nothing cannot relax the gate.
    """
    kept = load_baseline(repo) - set(stale)
    return _write_identities(repo, kept, accepted_at)


def new_findings(findings: list[SecurityFinding], baseline: set[str]) -> list[SecurityFinding]:
    """Findings whose identity is not in the accepted baseline."""
    return [f for f in findings if f.identity() not in baseline]
