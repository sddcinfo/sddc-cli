"""Fold a repo's existing static Pages content into the wiki's one deployment.

Some repos already publish bespoke editorial pages to GitHub Pages (e.g.
meetingscribe's how-it-works / benchmarking / hardware-scaling). GitHub Pages
allows ONE deployment per repo, so rather than skip the wiki or clobber the
marketing site, an optional repo-root ``wiki-merge.toml`` declares those pages +
assets. The wiki build copies them into its ``public/`` dir (preserving the
``static/`` path shape so the pages' relative ``../static/...`` refs resolve) and
adds them as sidebar nav entries, so a single Starlight Pages deployment serves
both the generated code wiki and the editorial pages. Codified + repeatable: the
config lives in the repo; the build reads it.
"""

from __future__ import annotations

import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_NAME = "wiki-merge.toml"


@dataclass
class MergePage:
    route: str
    src: str
    label: str


@dataclass
class MergeConfig:
    pages: list[MergePage] = field(default_factory=list)
    assets: list[str] = field(default_factory=list)
    replaces_workflow: str = ""


def load(repo_root: Path) -> MergeConfig | None:
    fp = repo_root / CONFIG_NAME
    if not fp.exists():
        return None
    data = tomllib.loads(fp.read_text(encoding="utf-8"))
    pages = [
        MergePage(route=str(p["route"]), src=str(p["src"]), label=str(p.get("label", p["route"])))
        for p in data.get("pages", [])
    ]
    return MergeConfig(
        pages=pages,
        assets=[str(a) for a in data.get("assets", [])],
        replaces_workflow=str(data.get("replaces_workflow", "")),
    )


def apply(repo_root: Path, site_dir: Path, cfg: MergeConfig) -> list[dict]:
    """Copy editorial pages + assets into ``public/``, drop the replaced workflow.

    Returns sidebar nav entries (``{label, link}``) for the editorial pages."""
    public = site_dir / "public"
    nav: list[dict] = []
    for p in cfg.pages:
        src = repo_root / p.src
        if not src.exists():
            continue
        dest = public / p.route / "index.html"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        nav.append({"label": p.label, "link": f"/{p.route}/"})
    # Assets keep their repo-relative path under public/ (paths start with
    # "static/", so they land at public/static/... and ../static refs resolve).
    for asset in cfg.assets:
        src = repo_root / asset
        dest = public / asset
        if src.is_dir():
            shutil.copytree(src, dest, dirs_exist_ok=True)
        elif src.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
    if cfg.replaces_workflow:
        (repo_root / ".github" / "workflows" / cfg.replaces_workflow).unlink(missing_ok=True)
    return nav
