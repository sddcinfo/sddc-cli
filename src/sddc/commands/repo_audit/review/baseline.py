"""Per-repo accepted-findings baseline for the deep-review tier.

Same regression-only contract as the security baseline: the committed
``.repo-audit/<repo>.review.baseline.json`` records the finding *identities*
(see ``ReviewFinding.identity``) the team has explicitly acknowledged, and the
gate blocks only identities absent from it. The acceptor must derive staleness
first (see ``report.derive_stale``) so a finding whose evidence is gone never
gets snapshotted as accepted.
"""

from __future__ import annotations

import json

from .. import store as lang_store
from ..security.naming import canonical_repo_name
from .model import ReviewFinding


def baseline_path(repo: str):
    # Canonical key so a source-side run (local dir name) and any future
    # publish-side consumer (public slug) resolve the SAME baseline file.
    return lang_store.committed_dir() / f"{canonical_repo_name(repo)}.review.baseline.json"


def load_baseline(repo: str) -> set[str]:
    fp = baseline_path(repo)
    if not fp.exists():
        return set()
    data = json.loads(fp.read_text(encoding="utf-8"))
    return set(data.get("identities", []))


def save_baseline(repo: str, findings: list[ReviewFinding], reviewed_at: str) -> set[str]:
    identities = sorted({f.identity() for f in findings})
    fp = baseline_path(repo)
    fp.parent.mkdir(parents=True, exist_ok=True)
    payload = {"repo": canonical_repo_name(repo), "accepted_at": reviewed_at, "identities": identities}
    lang_store.assert_no_prose(payload)
    fp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return set(identities)


def new_findings(findings: list[ReviewFinding], baseline: set[str]) -> list[ReviewFinding]:
    """Findings whose identity is not in the accepted baseline."""
    return [f for f in findings if f.identity() not in baseline]
