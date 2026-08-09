"""Private combined wiki: aggregate every repo's wiki inside the monorepo.

The opposite end of the topology from the per-repo public wikis. This walks
``repos/*`` for already-generated ``docs/wiki/`` trees, copies each under
``docs/wiki/<repo>/`` at the monorepo root, and renders ONE Starlight site whose
sidebar groups pages by repo - plus a fleet landing page. It is deliberately
NOT given a Pages workflow: the monorepo is the private state repo and this view
(which can reference operational context the public wikis cannot) is served
locally via ``sddc repo wiki serve --combined``, never published.

The per-repo markdown is copied verbatim - it is already self-contained (footnote
citations + Sources previews + GitHub source links to each public repo).
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from sddc.commands.repo_audit.security.naming import canonical_repo_name

from . import render

# Per-repo generated markdown location (Starlight native docs collection).
_CONTENT_REL = ("wiki-site", "src", "content", "docs")

_DESC_RE = re.compile(r'^description:\s*"?(.*?)"?\s*$', re.MULTILINE)
_TITLE_RE = re.compile(r'^title:\s*"?(.*?)"?\s*$', re.MULTILINE)


@dataclass
class RepoWiki:
    name: str
    wiki_dir: Path
    description: str = ""
    page_titles: dict[str, str] = field(default_factory=dict)  # slug -> title


def _frontmatter_field(md: str, pattern: re.Pattern[str]) -> str:
    m = pattern.search(md.split("---", 2)[1] if md.startswith("---") else md)
    return m.group(1).strip() if m else ""


def discover(repos_dir: Path) -> list[RepoWiki]:
    """Every repo under ``repos_dir`` that has a generated ``docs/wiki/index.md``."""
    out: list[RepoWiki] = []
    if not repos_dir.exists():
        return out
    for d in sorted(p for p in repos_dir.iterdir() if p.is_dir()):
        wiki_dir = d.joinpath(*_CONTENT_REL)
        index = wiki_dir / "index.md"
        if not index.exists():
            continue
        name = canonical_repo_name(d.name)
        idx_md = index.read_text(encoding="utf-8")
        rw = RepoWiki(name=name, wiki_dir=wiki_dir, description=_frontmatter_field(idx_md, _DESC_RE))
        for md in sorted(rw.wiki_dir.glob("*.md")):
            title = _frontmatter_field(md.read_text(encoding="utf-8"), _TITLE_RE) or md.stem
            rw.page_titles[md.stem] = title
        out.append(rw)
    return out


def _nested_sidebar(repos: list[RepoWiki]) -> list[dict]:
    # One collapsible group per repo. Built from the pages actually discovered on
    # disk (page_titles), so it stays in sync with content and never orphans a
    # link. (Starlight's sidebar schema rejects {autogenerate:{directory}} entries
    # here, so we emit explicit {label, link} items.)
    items: list[dict] = [{"label": "Fleet overview", "link": "/"}]
    for rw in repos:
        children = [{"label": rw.page_titles.get("index", rw.name), "link": f"/{rw.name}/"}]
        for slug in sorted(s for s in rw.page_titles if s != "index"):
            children.append({"label": rw.page_titles[slug], "link": f"/{rw.name}/{slug}/"})
        items.append({"label": rw.name, "items": children, "collapsed": True})
    return items


def _fleet_index(repos: list[RepoWiki]) -> str:
    lines = [
        "---",
        'title: "SDDC Fleet Wiki"',
        'description: "Private combined view of every repository\'s code wiki."',
        "---",
        "",
        "Combined, internal-only view of the code wikis for every repository in the",
        "fleet. Each repo's wiki is also published standalone to its own GitHub Pages;",
        "this aggregate adds cross-repo navigation and is never published.",
        "",
        "## Repositories",
        "",
    ]
    for rw in repos:
        desc = f" {rw.description}" if rw.description else ""
        n = len(rw.page_titles)
        lines.append(f"- [{rw.name}](/{rw.name}/) ({n} pages){(' -' + desc) if desc else ''}")
    lines.append("")
    return "\n".join(lines) + "\n"


def build_combined(monorepo_root: Path, repos_dir: Path) -> dict:
    """Aggregate per-repo wikis into a private combined Starlight site."""
    repos = discover(repos_dir)
    render.write_combined_site(monorepo_root, _nested_sidebar(repos))  # scaffold first
    out = monorepo_root.joinpath(*_CONTENT_REL)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.md").write_text(_fleet_index(repos), encoding="utf-8")
    total_pages = 1
    for rw in repos:
        dest = out / rw.name
        dest.mkdir(parents=True, exist_ok=True)
        for md in rw.wiki_dir.glob("*.md"):
            shutil.copy2(md, dest / md.name)
            total_pages += 1
    return {"repos": [rw.name for rw in repos], "pages": total_pages, "out": str(out)}
