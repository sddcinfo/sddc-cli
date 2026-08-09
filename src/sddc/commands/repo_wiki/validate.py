"""Validation gate: citations, quality, secrets.

Three checks per page, run on the synthesized bodies before anything is written
to the repo tree:

1. **Citation grounding (P0, fail-closed).** Every full ``[src: ...]`` citation
   is independently re-derived from the file at the build tree; a range/tag that
   does not reproduce is a fabricated or drifted reference.
2. **Secrets (P0, fail-closed).** ``redact.has_block_secret`` over each body -
   defense-in-depth, since these pages are committed to a PUBLIC repo.
3. **Quality (warnings).** Word count and citation density, reported but not
   blocking for the prototype.

``WikiReport.ok`` is True only when no page has an unverifiable citation or a
block secret.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from sddc.commands.repo_audit import redact, walk

from . import anchors

MIN_DENSITY = 1.0  # citations per 100 words (reported)
MIN_WORDS = 40


@dataclass
class PageReport:
    slug: str
    word_count: int
    citations: int
    unverifiable: list[str] = field(default_factory=list)
    has_secret: bool = False
    issues: list[str] = field(default_factory=list)

    @property
    def density(self) -> float:
        return round(self.citations / self.word_count * 100, 2) if self.word_count else 0.0


@dataclass
class WikiReport:
    repo: str
    pages: list[PageReport] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(not p.unverifiable and not p.has_secret for p in self.pages)

    @property
    def unverifiable_total(self) -> int:
        return sum(len(p.unverifiable) for p in self.pages)


def _validate_body(root: Path, slug: str, body: str, cache: dict[str, str | None]) -> PageReport:
    words = len(body.split())
    cites = anchors.parse_full(body)
    unverifiable: list[str] = []
    for path, _sha, start, end, tag in cites:
        if path not in cache:
            cache[path] = walk.read_text(root, path)
        text = cache[path]
        if text is None or not anchors.verify(text, start, end, tag):
            unverifiable.append(f"{path}#L{start}-{end}:{tag}")
    rep = PageReport(slug=slug, word_count=words, citations=len(cites), unverifiable=unverifiable)
    rep.has_secret = redact.has_block_secret(body)
    if words < MIN_WORDS:
        rep.issues.append(f"thin ({words} words)")
    if rep.density < MIN_DENSITY:
        rep.issues.append(f"low citation density ({rep.density}/100w)")
    if not cites:
        rep.issues.append("no citations")
    if rep.has_secret:
        rep.issues.append("BLOCK SECRET")
    if unverifiable:
        rep.issues.append(f"{len(unverifiable)} unverifiable citation(s)")
    return rep


def validate_pages(root: Path, repo: str, pages) -> WikiReport:
    """pages: iterable of objects with ``.slug`` and ``.body``."""
    cache: dict[str, str | None] = {}
    report = WikiReport(repo=repo)
    for p in pages:
        report.pages.append(_validate_body(root, p.slug, p.body, cache))
    return report
