"""Outbound-content policy: codex receives a sanitized representation only.

Codex is the sole external judge, but the repos are *pre-scrub*: raw file text
must not leave the box by default. Every default codex payload is structured /
normalized:

* ``delete`` validation → path class + ``classification`` + ``entrypoint_signals``
  + reference metadata. No content is needed to judge reachability.
* ``clean`` validation → ``rule_id`` + line numbers + a **normalized placeholder
  rendering** of the flagged line: private specifics (plan paths, dates, hosts,
  home paths, emails, IPs) replaced by typed tokens so codex judges narrative
  *shape*, not raw text. The Qwen rationale is never forwarded raw.

A block-level secret anywhere in a payload aborts the call outright. Raw
excerpts are available only through an explicit ``--allow-raw`` override on the
``validate`` command, which routes here via :func:`build_clean_payload`'s
``allow_raw`` flag and prints a warning at the call site.
"""

from __future__ import annotations

import re

from sddc.commands import precommit

# ── normalization (typed placeholders) ─────────────────────────
_NORMALIZERS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\.claude/plans/[^\s'\"`)]+"), "<PLAN_PATH>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}\b"), "<DATE>"),
    (re.compile(r"\bpromax[a-z0-9-]*", re.IGNORECASE), "<HOST>"),
    (re.compile(r"/(?:home|Users)/[A-Za-z0-9_.-]+"), "<HOME>"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "<EMAIL>"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "<IP>"),
    (re.compile(r"(?<![\w.])/(?:[A-Za-z0-9_.-]+/){2,}[A-Za-z0-9_.-]+"), "<PATH>"),
]


def normalize_line(text: str) -> str:
    """Replace private specifics with typed placeholders for outbound judgement."""
    out = text
    for pat, token in _NORMALIZERS:
        out = pat.sub(token, out)
    return out.strip()[:240]


# Operator-identity that must never appear verbatim in a published wiki, even
# inside a source citation that quotes a detection-rule file (the rule files
# themselves are preflight-excluded, but their cited excerpts are not). Unlike
# normalize_line this is line-preserving (no strip/truncate) and omits the broad
# <PATH>/<DATE> rules so cited code stays readable. Mirrors the operator-identity
# classes that ``sddc repo preflight`` blocks on.
_CITATION_REDACTORS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\.claude/plans/[^\s'\"`)]+"), "<PLAN_PATH>"),
    (re.compile(r"\bpromax[a-z0-9-]*", re.IGNORECASE), "<HOST>"),
    (re.compile(r"\bgb10-[a-f0-9]+\b", re.IGNORECASE), "<HOST>"),
    (re.compile(r"/(?:home|Users)/[A-Za-z0-9_.-]+"), "<HOME>"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "<EMAIL>"),
]


def redact_citation_line(text: str) -> str:
    """Scrub operator identity from a single cited source line (publish-safe)."""
    out = text
    for pat, token in _CITATION_REDACTORS:
        out = pat.sub(token, out)
    return out


# ── secret gate ────────────────────────────────────────────────
def _block_rules() -> list:
    return [r for r in precommit._rules() if r.severity == "block"]


def has_block_secret(text: str) -> bool:
    """True if any block-level precommit rule fires on this payload text."""
    for r in _block_rules():
        if r.pattern.search(text):
            return True
    return False


class RedactionError(Exception):
    """Raised when a payload contains a block-level secret and must not be sent."""


def _guard(text: str) -> None:
    if has_block_secret(text):
        raise RedactionError("payload contains a block-level secret; refusing to send to codex")


# ── codex payload builders (structured / normalized) ───────────
def build_delete_payload(record) -> dict:
    """Structured-only payload for a delete judgement (no file content)."""
    return {
        "action": "delete",
        "path_class": path_class(record.path),
        "lang": record.lang,
        "size": record.size,
        "classification": record.classification,
        "reason_code": record.recommendation.reason_code,
        "entrypoint_signals": sorted(record.entrypoint_signals),
        "finding_kinds": sorted({f.kind for f in record.findings}),
    }


def build_clean_payload(record, *, allow_raw: bool = False) -> dict:
    """Payload for a language judgement: rule ids + normalized line renderings.

    With ``allow_raw`` the raw flagged lines are included (explicit override).
    Either way a block-level secret aborts the call.
    """
    items = []
    for f in record.findings:
        rendered = f.text if allow_raw else normalize_line(f.text)
        _guard(rendered)
        items.append(
            {
                "line": f.line,
                "rule_id": f.rule_id,
                "kind": f.kind,
                "source": f.source,
                "rendered": rendered,
            }
        )
    return {
        "action": "clean",
        "path_class": path_class(record.path),
        "lang": record.lang,
        "raw": allow_raw,
        "findings": items,
    }


def path_class(rel: str) -> str:
    """Coarse, non-identifying bucket for a path (safe to send)."""
    low = rel.lower()
    if "/test" in low or low.startswith("test"):
        return "tests"
    if low.endswith(".md") or "/docs/" in low or low.startswith("docs/"):
        return "docs"
    if "/scripts/" in low or low.startswith("scripts/"):
        return "scripts"
    if low.endswith((".yaml", ".yml", ".toml", ".json", ".cfg", ".ini")):
        return "config"
    if low.endswith(".py"):
        return "python-src"
    return "other"
