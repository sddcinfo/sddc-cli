"""Data model for the deep-review tier (agent-produced code-review findings).

A ``ReviewFinding`` is the normalized output of the deep-review workflow: a
diver agent reads source guided by tier1/tier2 priors, and a fresh-context
adversarial verifier confirms or refutes each candidate (confidence 1-10; the
ingest pipeline only ever receives survivors). The split-cache discipline of
the language and security tiers applies unchanged: the committed projection
carries only enumerated/slugified/identity fields, the full projection adds the
prose (title, evidence excerpt, diver rationale, verifier reason, prior note).

``prior_contradicted`` marks findings that disprove a tier1 classification or
tier2 summary; the rate of those measures how trustworthy summary-guided
review is versus exhaustive reads.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from .. import store as lang_store
from ..security.model import meets

CATEGORIES = {
    "correctness",
    "concurrency",
    "security",
    "data-loss",
    "resource-leak",
    "error-handling",
    "api-contract",
    "perf",
    "test-gap",
}

SEVERITY_ORDER = {"critical": 4, "high": 3, "medium": 2, "low": 1}

# Verifier confidence floor for gating (Anthropic's production threshold in
# claude-code-security-review: keep only findings scored 8+ out of 10).
MIN_CONFIDENCE_DEFAULT = 8

_WS_RE = re.compile(r"\s+")

__all__ = [
    "CATEGORIES",
    "MIN_CONFIDENCE_DEFAULT",
    "SEVERITY_ORDER",
    "ReviewFinding",
    "ReviewRun",
    "anchor_of",
    "meets",
    "normalize_evidence",
]


def normalize_evidence(text: str) -> str:
    """Whitespace-collapse an evidence quote so the anchor survives reformat."""
    return _WS_RE.sub(" ", text or "").strip()


def anchor_of(evidence: str) -> str:
    """Short content hash of the normalized evidence quote.

    Committed-safe (it is a hash, not prose) and used at read time to detect
    staleness: when the quoted code no longer appears in the file, the finding
    is reported as stale rather than open.
    """
    norm = normalize_evidence(evidence)
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]


@dataclass
class ReviewFinding:
    path: str  # repo-relative posix path
    line: int  # informational only, NOT identity (drifts on edits)
    category: str  # one of CATEGORIES
    severity: str  # one of SEVERITY_ORDER
    finding_id: str  # kebab slug naming the BEHAVIOR, stable across runs
    symbol: str = ""  # slugified enclosing function/class
    confidence: int = 0  # verifier score 1-10
    prior_contradicted: bool = False  # finding disproves a tier1/tier2 prior
    anchor: str = ""  # anchor_of(excerpt); staleness probe, not identity
    reviewed_at: str = ""  # ISO timestamp of the verifying run
    model: str = ""  # e.g. "claude-fable-5"
    # prose: FULL projection only, never committed
    title: str = ""  # one-line human title
    excerpt: str = ""  # verbatim evidence quote from the file
    rationale: str = ""  # diver reasoning
    reason: str = ""  # verifier reasoning
    prior_note: str = ""  # which tier1/tier2 prior was contradicted, and how

    def identity(self) -> str:
        """Stable identity for baseline comparison and cross-run dedup.

        Deliberately excludes ``line`` (shifts on edits), ``severity`` and
        ``confidence`` (re-rated per run) and ``anchor`` (the quoted evidence
        gets reworded as code changes), so an accepted finding stays accepted
        across unrelated churn. Stability therefore rests on ``finding_id``;
        the workflow feeds known ids back to divers with a reuse instruction.
        """
        return f"review|{self.category}|{_id(self.finding_id)}|{self.path}|{_id(self.symbol)}"

    def committed(self) -> dict:
        return {
            "path": self.path,
            "line": self.line,
            "category": self.category,
            "severity": self.severity,
            "finding_id": _id(self.finding_id),
            "symbol": _id(self.symbol),
            "confidence": int(self.confidence),
            "prior_contradicted": bool(self.prior_contradicted),
            "anchor": self.anchor,
            "reviewed_at": self.reviewed_at,
            "model": self.model,
        }

    def full(self) -> dict:
        d = self.committed()
        d["title"] = self.title
        d["excerpt"] = self.excerpt
        d["rationale"] = self.rationale
        d["reason"] = self.reason
        d["prior_note"] = self.prior_note
        return d

    @classmethod
    def from_dict(cls, d: dict) -> ReviewFinding:
        return cls(
            path=d.get("path", ""),
            line=int(d.get("line", 0)),
            category=d.get("category", ""),
            severity=d.get("severity", "low"),
            finding_id=d.get("finding_id", ""),
            symbol=d.get("symbol", ""),
            confidence=int(d.get("confidence", 0)),
            prior_contradicted=bool(d.get("prior_contradicted", False)),
            anchor=d.get("anchor", ""),
            reviewed_at=d.get("reviewed_at", ""),
            model=d.get("model", ""),
            title=d.get("title", ""),
            excerpt=d.get("excerpt", ""),
            rationale=d.get("rationale", ""),
            reason=d.get("reason", ""),
            prior_note=d.get("prior_note", ""),
        )


def _id(value: str) -> str:
    """Slugify an identity component (committed-tier safe, drift-resistant)."""
    return lang_store._slug(value)


@dataclass
class ReviewRun:
    """One ingested workflow run.

    ``finalized_paths`` are the files that were deep-dived AND had every
    candidate adjudicated this run (no deferrals). Only those get replacement
    merge semantics; everything else merges additively so partial or
    summary-tier coverage never erases unresolved prior findings.
    """

    repo: str
    run_id: str
    reviewed_at: str
    model: str
    finalized_paths: list[str] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    findings: list[ReviewFinding] = field(default_factory=list)

    def summary(self) -> dict:
        """Numeric-only run record kept in the store's ``runs`` history."""
        clean_metrics = {k: v for k, v in self.metrics.items() if isinstance(v, (int, float, bool))}
        return {
            "run_id": _id(self.run_id),
            "reviewed_at": self.reviewed_at,
            "model": self.model,
            "finalized_path_count": len(self.finalized_paths),
            "finding_count": len(self.findings),
            "metrics": clean_metrics,
        }
