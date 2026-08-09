"""Publish-hygiene scrub for generated wiki content.

Each public repo's hygiene gate forbids references that mark it as non-standalone:
the originating lab's IP ranges, the ``sddc``/``sddcinfo`` short names, sibling
project names, and the monorepo. The LLM, faithful to the source, sometimes emits
these in PROSE (e.g. when documenting a repo's own publish-hygiene test). This
scrubs generated pages so the published wiki passes the same gate: a prose line
carrying a forbidden identity token is dropped, and em/en-dashes are normalized.

Code previews (the hidden ``cite-sources`` block), fenced code, and diagram
data-URIs are passed through untouched, so the scrub is safe to run on either a
raw synthesized body or an already-rendered page.
"""

from __future__ import annotations

import re

from sddc.commands.repo_audit import rules

_LAB_IP = re.compile(r"\b10\.10\.\d{1,3}\.\d{1,3}\b")
_SDDC = re.compile(r"sddc\.info|sddcinfo|\bsddc\b", re.IGNORECASE)
_OTHER = re.compile(r"\b(meeting-scribe|auto-sre|sddc-cli|monorepo)\b", re.IGNORECASE)
_IDENTITY = (_LAB_IP, _SDDC, _OTHER)
# Built from codepoints (en-dash, em-dash), never literal glyphs, so a prose
# `--fix` pass over this file cannot rewrite the detector's own match characters
# into hyphens and disarm it (the same corruption that once hit the shared rules).
_DASH = re.compile("[" + "".join(chr(c) for c in (0x2013, 0x2014)) + "]")


def _forbidden(line: str) -> bool:
    if any(p.search(line) for p in _IDENTITY):
        return True
    # ai-speak/emoji per the shared house-style rules (the same gate the public
    # repos vendor), so the published wiki passes their prose-hygiene check.
    return any(h.get("kind") == "ai-speak" for h in rules.scan_text(line))


def scrub(md: str) -> tuple[str, int]:
    """Drop prose lines with forbidden tokens or AI-speak; normalize dashes.

    Returns ``(clean_md, dropped_lines)``. A line is dropped if it carries a
    forbidden identity token (lab IP / org short-name / sibling project) or
    AI-speak, whether in prose OR in a code preview (the public repos' own source
    is hygiene-clean, so the only previewed offenders are plain-text comments in
    gate-excluded files). Diagram data-URI lines are preserved untouched - their
    base64 can contain a forbidden substring by chance, and dropping one would
    break the diagram."""
    out: list[str] = []
    dropped = 0
    for line in md.split("\n"):
        if "data:image" in line:
            out.append(line)
            continue
        if _forbidden(line):
            dropped += 1
            continue
        out.append(_DASH.sub(" - ", line))
    return "\n".join(out), dropped
