"""Render synthesized pages to the repo tree + fill the Astro Starlight scaffold.

Writes three things into the target repo, all idempotent:

* ``docs/wiki/*.md`` - the generated markdown (with Starlight frontmatter), the
  reviewable source of truth (audit-excluded, see ``walk._SKIP_PREFIXES``).
* ``wiki-site/`` - the Astro Starlight scaffold copied from the pinned template,
  plus a generated ``wiki.gen.json`` carrying site/base/title/sidebar.
* ``.github/workflows/wiki-pages.yml`` - the Pages deploy workflow.

The static scaffold files come verbatim from ``templates/`` so every repo builds
with the same pinned dependency versions; only ``wiki.gen.json`` varies per repo.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from . import diagrams, footnotes, hygiene, merge
from .plan import WikiPlan
from .synth import Page

_TITLE_RE = re.compile(r'^title:\s*"?(.*?)"?\s*$', re.MULTILINE)

_TEMPLATES = Path(__file__).parent / "templates"
_SCAFFOLD_SKIP = {"node_modules", "dist", ".astro"}

# Files the template used to ship but no longer does. _copy_scaffold only
# overlays what the CURRENT template contains (it must never delete a repo's
# own content or customizations, so it can't just prune anything missing from
# the template), so a removed template file has to be tombstoned explicitly
# here or it lingers forever in every wiki-site scaffolded before the removal.
_SCAFFOLD_TOMBSTONES = ("postcss.config.mjs",)


def _frontmatter(title: str, description: str = "") -> str:
    lines = ["---", f"title: {json.dumps(title)}"]
    if description:
        lines.append(f"description: {json.dumps(description)}")
    lines.append("---")
    return "\n".join(lines)


def content_dir(repo_root: Path) -> Path:
    """Where generated markdown lives: the Starlight native docs collection."""
    return repo_root / "wiki-site" / "src" / "content" / "docs"


def write_pages(
    repo_root: Path,
    repo: str,
    pages: list[Page],
    plan: WikiPlan,
    *,
    sha12: str,
    diag_counts: dict | None = None,
    cite_counts: dict | None = None,
) -> Path:
    """Write the page markdown, replacing any prior generated pages.

    ```d2``` blocks are rendered to inline SVG (:mod:`diagrams`) and inline
    citations become hover chips (:mod:`footnotes`). The section list is NOT
    duplicated in the body - Starlight's auto-generated left sidebar is the nav."""
    out = content_dir(repo_root)
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*.md"):
        old.unlink()
    legacy = repo_root / "docs" / "wiki"  # migrate off the old out-of-tree location
    if legacy.exists():
        shutil.rmtree(legacy)
    for p in pages:
        body = p.body.strip() or (f"Code wiki for **{repo}**." if p.slug == "index" else "")
        body, _ = hygiene.scrub(body)  # drop publish-forbidden identity refs first
        body, ok, drop = diagrams.render(body)
        if diag_counts is not None:
            diag_counts["ok"] = diag_counts.get("ok", 0) + ok
            diag_counts["drop"] = diag_counts.get("drop", 0) + drop
        body, stray = footnotes.transform(body, repo_root, sha12)
        if cite_counts is not None:
            cite_counts["stripped"] = cite_counts.get("stripped", 0) + stray
        title = repo if p.slug == "index" else p.title
        desc = plan.overview_focus if p.slug == "index" else ""
        name = "index.md" if p.slug == "index" else f"{p.slug}.md"
        (out / name).write_text(f"{_frontmatter(title, desc)}\n\n{body}\n", encoding="utf-8")
    return out


def _copy_scaffold(dst: Path) -> None:
    src = _TEMPLATES / "wiki-site"
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.rglob("*"):
        rel = item.relative_to(src)
        if set(rel.parts) & _SCAFFOLD_SKIP:
            continue
        target = dst / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
    for rel in _SCAFFOLD_TOMBSTONES:
        (dst / rel).unlink(missing_ok=True)


def _title_of(md: Path) -> str:
    text = md.read_text(encoding="utf-8", errors="ignore")
    frontmatter = text.split("---", 2)[1] if text.startswith("---") else ""
    m = _TITLE_RE.search(frontmatter)
    return m.group(1).strip() if m else md.stem


def _merge_sidebar(repo_root: Path, guides: list[dict]) -> list[dict]:
    """Explicit sidebar for a merged site: wiki pages + editorial guides.

    Autogenerate can't be mixed with link entries in Starlight's sidebar array,
    so when we add editorial nav we build the wiki nav explicitly from the pages
    on disk (index first, then NN-ordered sections)."""
    docs: list[dict] = []
    for md in sorted(content_dir(repo_root).glob("*.md")):
        slug = md.stem
        docs.append({"label": _title_of(md), "link": "/" if slug == "index" else f"/{slug}/"})
    out: list[dict] = [{"label": "Documentation", "items": docs}]
    if guides:
        out.append({"label": "Guides", "items": guides})
    return out


def write_site(repo_root: Path, repo: str, *, site: str, base: str, description: str = "") -> Path:
    """Copy the scaffold and write the per-repo wiki.gen.json + Pages workflow.

    If the repo declares a ``wiki-merge.toml`` (existing static Pages content,
    e.g. meetingscribe's editorial pages), those pages/assets are folded into the
    wiki's single deployment and added as sidebar nav (:mod:`merge`)."""
    site_dir = repo_root / "wiki-site"
    _copy_scaffold(site_dir)
    cfg = merge.load(repo_root)
    sidebar = None  # null => Starlight auto-generates nav from the pages on disk
    if cfg:
        guides = merge.apply(repo_root, site_dir, cfg)
        sidebar = _merge_sidebar(repo_root, guides)  # explicit nav (wiki + guides)
    gen = {
        "site": site,
        "base": base,
        "title": f"{repo} wiki",
        "description": description or f"Code-architecture wiki for {repo}.",
        "sidebar": sidebar,
        "social": [],
    }
    (site_dir / "wiki.gen.json").write_text(json.dumps(gen, indent=2) + "\n", encoding="utf-8")
    _write_pages_workflow(repo_root)
    return site_dir


def _has_existing_pages_workflow(wf_dir: Path) -> bool:
    """True if a non-wiki workflow already deploys GitHub Pages.

    GitHub Pages allows ONE deployment per repo, so a second deploy workflow
    would race/clobber the first (e.g. meetingscribe's marketing site)."""
    if not wf_dir.exists():
        return False
    for wf in wf_dir.glob("*.y*ml"):
        if wf.name == "wiki-pages.yml":
            continue
        text = wf.read_text(encoding="utf-8", errors="ignore")
        if "actions/deploy-pages" in text or "actions/upload-pages-artifact" in text:
            return True
    return False


def _write_pages_workflow(repo_root: Path) -> bool:
    """Write the wiki Pages workflow unless the repo already deploys Pages.

    Returns True if written. When an existing Pages workflow is present (e.g. a
    marketing site), we DO NOT add a second one - the wiki markdown is still
    committed (and surfaced via the combined view); merging it into the existing
    Pages build is a deliberate per-repo step, not an automatic clobber."""
    wf_dir = repo_root / ".github" / "workflows"
    if _has_existing_pages_workflow(wf_dir):
        (wf_dir / "wiki-pages.yml").unlink(missing_ok=True)  # never leave a conflicting one
        return False
    wf_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_TEMPLATES / "wiki-pages.yml", wf_dir / "wiki-pages.yml")
    return True


def write_combined_site(monorepo_root: Path, sidebar: list[dict]) -> Path:
    """Scaffold for the PRIVATE combined wiki: no Pages workflow, local base.

    The monorepo is the private state repo, so the combined view is served
    locally (``sddc repo wiki serve --combined``) and never deployed - hence no
    ``wiki-pages.yml`` is written."""
    site_dir = monorepo_root / "wiki-site"
    _copy_scaffold(site_dir)
    gen = {
        # Served via `sddc repo wiki serve --combined`, which binds 0.0.0.0 by
        # default so the private fleet wiki is reachable from another machine.
        # This canonical is cosmetic (no Pages deploy); binding is set at serve time.
        "site": "http://0.0.0.0:4321",
        "base": "/",
        "title": "SDDC Fleet Wiki",
        "description": "Private combined view of every repository's code wiki.",
        "sidebar": sidebar,
        "social": [],
    }
    (site_dir / "wiki.gen.json").write_text(json.dumps(gen, indent=2) + "\n", encoding="utf-8")
    return site_dir
