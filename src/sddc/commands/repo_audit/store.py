"""Two-tier metadata store + freshness logic for the repo audit.

Two JSONL tiers per repo:

* **Committed, redacted** - ``<monorepo>/.repo-audit/<repo>.jsonl``. One record
  per file containing *only* enumerated codes, hashes, line numbers and the
  ``entrypoint_signals`` set. It carries **zero free text** (no rationale, no
  codex reason prose, no raw/normalized excerpt), so committing it can never
  restate private migration/plan content into git history.
* **Gitignored, full** - ``~/.sddc/repo-audit/<repo>.full.jsonl``. Mirrors the
  committed record and additionally holds the prose fields (``rationale``,
  codex ``reason``, raw excerpt) used to render the local report and diffs.
  Never committed, never published.

Freshness is keyed on more than the file's own bytes:

* language-derived fields (findings, classification, ``clean`` recommendations,
  codex verdicts) are reused only when ``sha256`` **and** every policy hash
  (``rules_hash``/``prompt_hash``/``rubric_hash``/``model_id``) match; and
* dependency-derived fields (``entrypoint_signals`` and therefore every
  ``delete`` eligibility decision) are additionally re-keyed on
  ``repo_inventory_hash`` and recomputed whenever the tracked inventory changes,
  because an importer/registration/link can change in *another* file while this
  file's own bytes are unchanged.

The repo-level codex sweep is stored separately, keyed on
``repo_inventory_hash``, since it is repo-level rather than per-file state.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

# ── enumerated vocabularies (the committed tier must stay structured) ──
CLASSIFICATIONS = {"keep", "dead", "one-off", "migration", "stale", "generated"}
ACTIONS = {"keep", "delete", "clean"}
FINDING_KINDS = {
    "past-tense",
    "migration-commentary",
    "plan-content",
    "dead-code",
    "one-off-script",
    "em-dash",
    "ai-speak",
    "transitional",
    "standards",
    "debug-artifact",
    "noise-comment",
    "oversized-file",
    "software-version",
    "doc-accuracy",
}
# Line-level finding kinds that mean "revise this file" (a ``clean`` action), as
# opposed to the file-level obsolescence classifications that drive ``delete`` and
# the tracked-only flags (``oversized-file`` break-down plan, ``software-version``
# version-bump plan, ``doc-accuracy`` documentation fixes), which are surfaced for
# follow-up rather than auto-cleaned.
REVISION_KINDS = FINDING_KINDS - {
    "dead-code",
    "one-off-script",
    "oversized-file",
    "software-version",
    "doc-accuracy",
}

# House line-count ceiling. Files above this are tracked for a break-down plan.
MAX_FILE_LINES = 1000
AI_STATES = {"ok", "pending", "failed"}

_SLUG_RE = re.compile(r"[^a-z0-9-]+")


def _slug(value: str | None) -> str:
    """Coerce an arbitrary string into a safe enumerated code (committed-tier)."""
    if not value:
        return ""
    return _SLUG_RE.sub("-", value.strip().lower()).strip("-")[:48]


# ── locations ──────────────────────────────────────────────────


def monorepo_root() -> Path:
    """Root of the sddcinfo monorepo, where the committed cache lives.

    Overridable with ``SDDC_REPO_AUDIT_DIR`` (used by tests).
    """
    override = os.environ.get("SDDC_REPO_AUDIT_ROOT")
    if override:
        return Path(override)
    from sddc.creds import state_root

    return state_root()


def committed_dir() -> Path:
    return monorepo_root() / ".repo-audit"


def full_cache_dir() -> Path:
    override = os.environ.get("SDDC_REPO_AUDIT_FULL_DIR")
    if override:
        return Path(override)
    return Path.home() / ".sddc" / "repo-audit"


def committed_path(repo: str) -> Path:
    return committed_dir() / f"{repo}.jsonl"


def full_path(repo: str) -> Path:
    return full_cache_dir() / f"{repo}.full.jsonl"


def sweep_committed_path(repo: str) -> Path:
    return committed_dir() / f"{repo}.sweep.json"


def sweep_full_path(repo: str) -> Path:
    return full_cache_dir() / f"{repo}.sweep.full.json"


def wiki_summary_path(repo: str) -> Path:
    """Per-file architectural summaries used to ground the LLM wiki.

    Gitignored scratch alongside the full cache (``~/.sddc/repo-audit/``), NEVER
    committed: the summaries are prose, and the committed ``.repo-audit/`` tier is
    asserted prose-free (:func:`assert_no_prose`). Regenerable from source.
    """
    return full_cache_dir() / f"{repo}.wiki.jsonl"


# ── records ────────────────────────────────────────────────────


@dataclass
class Finding:
    kind: str  # one of FINDING_KINDS
    line: int
    rule_id: str
    source: str  # "regex" | "qwen"
    severity: str  # "warn" | "block"
    text: str = ""  # raw line - FULL CACHE ONLY, never committed

    def committed(self) -> dict:
        return {
            "kind": self.kind,
            "line": self.line,
            "rule_id": _slug(self.rule_id),
            "source": self.source,
            "severity": self.severity,
        }

    def full(self) -> dict:
        d = self.committed()
        d["text"] = self.text
        return d


@dataclass
class Recommendation:
    action: str = "keep"  # one of ACTIONS
    confidence: float = 0.0
    reason_code: str = ""
    rationale: str = ""  # prose - FULL CACHE ONLY

    def committed(self) -> dict:
        return {
            "action": self.action,
            "confidence": round(float(self.confidence), 3),
            "reason_code": _slug(self.reason_code),
        }

    def full(self) -> dict:
        d = self.committed()
        d["rationale"] = self.rationale
        return d


@dataclass
class CodexVerdict:
    agree: bool | None = None  # None == not yet validated
    reason_code: str = ""
    reason: str = ""  # prose - FULL CACHE ONLY

    def committed(self) -> dict:
        return {"agree": self.agree, "reason_code": _slug(self.reason_code)}

    def full(self) -> dict:
        d = self.committed()
        d["reason"] = self.reason
        return d


@dataclass
class FileRecord:
    path: str
    sha256: str
    size: int
    lang: str
    scanned_at: str
    policy: dict = field(default_factory=dict)
    ai_state: str = "pending"
    entrypoint_signals: list[str] = field(default_factory=list)
    classification: str = "keep"
    findings: list[Finding] = field(default_factory=list)
    recommendation: Recommendation = field(default_factory=Recommendation)
    codex_verdict: CodexVerdict = field(default_factory=CodexVerdict)

    def committed(self) -> dict:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "size": self.size,
            "lang": self.lang,
            "scanned_at": self.scanned_at,
            "policy": self.policy,
            "ai_state": self.ai_state,
            "entrypoint_signals": sorted(self.entrypoint_signals),
            "classification": self.classification,
            "findings": [f.committed() for f in self.findings],
            "recommendation": self.recommendation.committed(),
            "codex_verdict": self.codex_verdict.committed(),
        }

    def full(self) -> dict:
        d = self.committed()
        d["findings"] = [f.full() for f in self.findings]
        d["recommendation"] = self.recommendation.full()
        d["codex_verdict"] = self.codex_verdict.full()
        return d

    @classmethod
    def from_full(cls, d: dict) -> FileRecord:
        return cls(
            path=d["path"],
            sha256=d.get("sha256", ""),
            size=int(d.get("size", 0)),
            lang=d.get("lang", ""),
            scanned_at=d.get("scanned_at", ""),
            policy=d.get("policy", {}),
            ai_state=d.get("ai_state", "pending"),
            entrypoint_signals=list(d.get("entrypoint_signals", [])),
            classification=d.get("classification", "keep"),
            findings=[
                Finding(
                    kind=f.get("kind", ""),
                    line=int(f.get("line", 0)),
                    rule_id=f.get("rule_id", ""),
                    source=f.get("source", ""),
                    severity=f.get("severity", "warn"),
                    text=f.get("text", ""),
                )
                for f in d.get("findings", [])
            ],
            recommendation=Recommendation(
                action=d.get("recommendation", {}).get("action", "keep"),
                confidence=float(d.get("recommendation", {}).get("confidence", 0.0)),
                reason_code=d.get("recommendation", {}).get("reason_code", ""),
                rationale=d.get("recommendation", {}).get("rationale", ""),
            ),
            codex_verdict=CodexVerdict(
                agree=d.get("codex_verdict", {}).get("agree"),
                reason_code=d.get("codex_verdict", {}).get("reason_code", ""),
                reason=d.get("codex_verdict", {}).get("reason", ""),
            ),
        )

    # ── freshness helpers ──
    def language_fresh(self, sha256: str, policy: dict) -> bool:
        """Reuse language-derived fields only when content + every policy hash
        match (model/prompt/rubric/rules)."""
        if self.sha256 != sha256 or self.ai_state != "ok":
            return False
        keys = ("rules_hash", "prompt_hash", "rubric_hash", "model_id")
        return all(self.policy.get(k) == policy.get(k) for k in keys)

    def deps_fresh(self, repo_inventory_hash: str) -> bool:
        """Reuse dependency-derived fields only when the whole tracked inventory
        is unchanged (a new importer in another file must invalidate this)."""
        return self.policy.get("repo_inventory_hash") == repo_inventory_hash


# ── load / save ────────────────────────────────────────────────


def load(repo: str) -> dict[str, FileRecord]:
    """Load the richest available tier (full cache preferred for prose)."""
    fp = full_path(repo)
    if not fp.exists():
        fp = committed_path(repo)
    if not fp.exists():
        return {}
    out: dict[str, FileRecord] = {}
    for line in fp.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rec = FileRecord.from_full(json.loads(line))
        out[rec.path] = rec
    return out


def save(repo: str, records: list[FileRecord]) -> None:
    """Persist both tiers. Committed tier is asserted prose-free on the way out."""
    records = sorted(records, key=lambda r: r.path)

    committed_dir().mkdir(parents=True, exist_ok=True)
    full_cache_dir().mkdir(parents=True, exist_ok=True)

    committed_lines = []
    for r in records:
        d = r.committed()
        assert_no_prose(d)
        committed_lines.append(json.dumps(d, sort_keys=True))
    committed_path(repo).write_text("\n".join(committed_lines) + "\n", encoding="utf-8")

    full_lines = [json.dumps(r.full(), sort_keys=True) for r in records]
    full_path(repo).write_text("\n".join(full_lines) + "\n", encoding="utf-8")


def save_sweep(repo: str, sweep: dict, repo_inventory_hash: str) -> None:
    committed_dir().mkdir(parents=True, exist_ok=True)
    full_cache_dir().mkdir(parents=True, exist_ok=True)
    # committed: structured paths only (no `missed`/prose detail)
    committed = {
        "repo_inventory_hash": repo_inventory_hash,
        "false_delete": sorted(sweep.get("false_delete", [])),
        "missed": sorted(sweep.get("missed", [])),
        "scanned_at": sweep.get("scanned_at", ""),
    }
    assert_no_prose(committed)
    sweep_committed_path(repo).write_text(json.dumps(committed, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    sweep_full_path(repo).write_text(
        json.dumps({**sweep, "repo_inventory_hash": repo_inventory_hash}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def load_sweep(repo: str) -> dict:
    fp = sweep_full_path(repo)
    if not fp.exists():
        fp = sweep_committed_path(repo)
    if not fp.exists():
        return {}
    return json.loads(fp.read_text(encoding="utf-8"))


# ── committed-tier safety guard ────────────────────────────────

# Keys that may carry free-form prose; they must never reach the committed tier.
# "title" and "prior_note" belong to the review tier's full projection only.
_PROSE_KEYS = {"rationale", "reason", "text", "excerpt", "snippet", "raw", "title", "prior_note"}


def assert_no_prose(obj: object) -> None:
    """Raise if a committed-tier structure contains a prose field.

    Defence-in-depth behind the redacted-schema design: even if a future change
    adds a prose field to a committed record, this fails loudly rather than
    silently leaking private text into git history.
    """

    def walk(o: object, path: str) -> None:
        if isinstance(o, dict):
            for k, v in o.items():
                if k in _PROSE_KEYS:
                    raise ValueError(
                        f"committed record carries prose field {path}.{k!r} "
                        f"- prose belongs only in the gitignored full cache"
                    )
                walk(v, f"{path}.{k}")
        elif isinstance(o, list):
            for i, v in enumerate(o):
                walk(v, f"{path}[{i}]")

    walk(obj, "")


def to_jsonable(rec: FileRecord) -> dict:
    """Convenience for tests / reports."""
    return asdict(rec)
