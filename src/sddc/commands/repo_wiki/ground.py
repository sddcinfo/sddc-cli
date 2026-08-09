"""Grounding: assemble the per-file facts the wiki is built from.

Pulls together, for one repo at one commit:

* the file roster (``walk.auditable_files`` - already excludes generated wiki),
* the tier1/tier2 audit record per file (``store.load`` - classification +
  reachability signals from the scans we already ran),
* the per-file architectural summary (``scan.wiki_summary_scan`` - refreshed
  here so the wiki is never built on stale understanding), and
* structural importance derived from ``depgraph`` signals,

into a :class:`Grounding` consumed by the planner and synthesizer. Nothing here
calls the model except the summary refresh, which is itself cached.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from sddc.commands.release import _git
from sddc.commands.repo_audit import depgraph, scan, store, walk

_IMPORTED_BY_RE = re.compile(r"imported-by:(\d+)")


def head_sha12(root: Path) -> str:
    res = _git(root, "rev-parse", "--short=12", "HEAD", check=False)
    sha = res.stdout.strip()
    return sha or "0" * 12


def _importance(signals: list[str], lang: str) -> int:
    """Coarse importance score for section planning (higher = more central)."""
    score = 0
    for s in signals:
        m = _IMPORTED_BY_RE.fullmatch(s)
        if m:
            score += min(int(m[1]), 20) * 2
        elif s == "cli-registered":
            score += 25
        elif s == "manifest-ref":
            score += 8
        elif s in ("ci-ref", "docs-link", "source-ref"):
            score += 3
    if lang in walk.CODE_LANGS:
        score += 2
    return score


@dataclass
class FileFact:
    path: str
    lang: str
    size: int
    role: str
    summary: str
    classification: str
    signals: list[str] = field(default_factory=list)
    importance: int = 0


@dataclass
class Grounding:
    root: Path
    name: str
    sha12: str
    files: list[FileFact]
    readme: str | None = None

    def by_path(self) -> dict[str, FileFact]:
        return {f.path: f for f in self.files}


def _find_readme(root: Path) -> str | None:
    for cand in ("README.md", "readme.md", "README.MD"):
        text = walk.read_text(root, cand)
        if text:
            return text
    return None


def gather(
    root: Path,
    name: str,
    *,
    full: bool = False,
    persist: bool = True,
) -> tuple[Grounding, dict]:
    """Build the grounding for ``root`` under canonical ``name``.

    Returns ``(grounding, summary_stats)``. ``persist=False`` (release clones)
    refreshes summaries without writing the cache file.
    """
    summary_stats = scan.wiki_summary_scan(root, name, full=full, persist=persist)
    summaries: dict[str, dict] = summary_stats.pop("summaries", {})
    records = store.load(name)
    graph = depgraph.RepoGraph(root)

    files: list[FileFact] = []
    for rel in walk.auditable_files(root):
        lang = walk.lang_of(rel)
        signals = graph.signals(rel)
        s = summaries.get(rel, {})
        rec = records.get(rel)
        text = walk.read_text(root, rel)
        files.append(
            FileFact(
                path=rel,
                lang=lang,
                size=len((text or "").encode("utf-8", "ignore")),
                role=str(s.get("role", "")),
                summary=str(s.get("summary", "")),
                classification=rec.classification if rec else "keep",
                signals=signals,
                importance=_importance(signals, lang),
            )
        )
    files.sort(key=lambda f: (-f.importance, f.path))
    grounding = Grounding(root=root, name=name, sha12=head_sha12(root), files=files, readme=_find_readme(root))
    return grounding, summary_stats
