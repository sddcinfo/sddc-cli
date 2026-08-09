"""Pipeline orchestration: ground -> plan -> synth -> validate -> render.

``build_repo`` runs the full per-repo build and (optionally) writes the wiki into
the repo tree. ``build_for_publish`` is the fail-closed entry the R2R publish
flow calls on the cleaned clone: it ensures the tier1/tier2 audit scans are fresh
first (re-scanning when the backend is up, refusing when it is down and stale),
builds under the canonical repo name without persisting the temp clone's cache,
and refuses to return a wiki that fails validation (unverifiable citation or a
block secret).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from sddc.commands.repo_audit import llm, scan, store, walk

from . import anchors, diagrams, ground, incremental, render, synth, validate
from . import plan as plan_mod

# The Pages site URL is NOT hardcoded into committed files (it names the hosting
# org, which the publish-hygiene gate forbids). It is supplied at deploy time via
# the WIKI_SITE env in the Pages workflow (derived from the GitHub context); the
# committed wiki.gen.json carries an empty site and astro.config reads the env.
PAGES_SITE = ""


class WikiError(Exception):
    """Fatal wiki build/publish condition (e.g. stale-and-offline, unsafe page)."""


@dataclass
class BuildResult:
    repo: str
    sha12: str
    plan: plan_mod.WikiPlan
    pages: list[synth.Page]
    report: validate.WikiReport
    summary_stats: dict
    diagrams: dict = field(default_factory=dict)
    cites: dict = field(default_factory=dict)


def _anchor_index(g: ground.Grounding):
    by_file: dict[str, list[anchors.Anchor]] = {}
    by_token: dict[str, anchors.Anchor] = {}
    for f in g.files:
        text = walk.read_text(g.root, f.path)
        if not text:
            continue
        ancs = anchors.anchors_for(f.path, text)
        by_file[f.path] = ancs
        for a in ancs:
            by_token[a.token] = a
    return by_file, by_token


def pages_base(name: str, base_override: str | None = None) -> str:
    """GitHub Pages base path. ``/<repo>`` by default; override for repos whose
    Pages root is already used (e.g. ``/meetingscribe/wiki``)."""
    return base_override or f"/{name}"


def _src_sidecar(root: Path) -> Path:
    """Committed raw-source sidecar: the plan + RAW page bodies (pre-render).
    Anchored regeneration revises THIS against current code instead of writing
    from scratch, keeping structure stable + only-what-changed rewritten."""
    return root / "wiki-site" / "wiki.src.json"


def _load_src(root: Path) -> tuple[plan_mod.WikiPlan, dict[str, str]] | None:
    fp = _src_sidecar(root)
    if not fp.exists():
        return None
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except json.JSONDecodeError, OSError:
        return None
    wplan = plan_mod.WikiPlan.from_obj(data.get("plan") or {})
    if not wplan.sections:
        return None
    bodies = {p["slug"]: p.get("body", "") for p in (data.get("pages") or []) if isinstance(p, dict) and p.get("slug")}
    return wplan, bodies


def _write_src(root: Path, wplan: plan_mod.WikiPlan, pages: list[synth.Page]) -> None:
    payload = {
        "plan": json.loads(wplan.to_json()),
        "pages": [{"slug": p.slug, "title": p.title, "body": p.body, "sources": p.sources} for p in pages],
    }
    fp = _src_sidecar(root)
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def build_repo(
    root: Path,
    name: str,
    *,
    full: bool = False,
    persist: bool = True,
    use_llm: bool = True,
    base_override: str | None = None,
    write: bool = True,
    incremental_build: bool = False,
    anchor: bool = True,
) -> BuildResult:
    g, stats = ground.gather(root, name, full=full, persist=persist)
    by_file, by_token = _anchor_index(g)
    # Anchored regeneration: revise the committed raw source against the current
    # code (stable structure, citations re-validated) rather than from scratch.
    # ``full`` / ``anchor=False`` force a from-scratch rebuild that restructures.
    prior = _load_src(root) if (anchor and not full and not incremental_build) else None
    if incremental_build:
        # Reuse the cached plan + already-synthesized pages; re-synth only what
        # changed (cheap per-commit rebuilds; avoids a full re-synth on big repos).
        wplan, pages, inc = incremental.build(g, by_file, by_token, use_llm=use_llm)
        stats.update(inc)
    elif prior is not None:
        prior_plan, prior_bodies = prior
        wplan = plan_mod.make_plan(g, use_llm=use_llm, prior=prior_plan)
        pages = synth.synth_all(g, wplan, by_file, by_token, priors=prior_bodies)
        stats["anchored"] = len(prior_bodies)
    else:
        wplan = plan_mod.make_plan(g, use_llm=use_llm)
        pages = synth.synth_all(g, wplan, by_file, by_token)
    report = validate.validate_pages(root, name, pages)
    diag: dict = {}
    cites: dict = {}
    if write:
        diagrams.ensure_d2()  # codified, idempotent install of the pinned d2
        _write_src(root, wplan, pages)  # persist raw source for the next anchored regen
        render.write_pages(root, name, pages, wplan, sha12=g.sha12, diag_counts=diag, cite_counts=cites)
        render.write_site(root, name, site=PAGES_SITE, base=pages_base(name, base_override))
    return BuildResult(
        repo=name,
        sha12=g.sha12,
        plan=wplan,
        pages=pages,
        report=report,
        summary_stats=stats,
        diagrams=diag,
        cites=cites,
    )


def stale_audit_files(root: Path, name: str) -> list[str]:
    """Auditable files whose tier1/tier2 record is missing or not language-fresh."""
    per_file, inv_hash = walk.inventory(root)
    policy = scan.build_policy(root, inv_hash)
    prior = store.load(name)
    stale: list[str] = []
    for rel, sha in per_file.items():
        rec = prior.get(rel)
        if rec is None or not rec.language_fresh(sha, policy):
            stale.append(rel)
    return stale


def ensure_audit_fresh(root: Path, name: str) -> None:
    """Fail-closed freshness: re-scan when the backend is up; refuse when it is
    down and anything is stale (never publish on stale understanding)."""
    if llm.backend_available():
        scan.scan_repo(root, name, ai=True)
        return
    stale = stale_audit_files(root, name)
    if stale:
        raise WikiError(
            f"audit scans stale for {name} ({len(stale)} files) and the Qwen backend is down; "
            "refusing to build the publish wiki on stale understanding"
        )


def build_for_publish(clone_dir: Path, canonical_name: str, *, base_override: str | None = None) -> BuildResult | None:
    """R2R entry: render the committed wiki (or generate it), refuse unsafe output.

    SINGLE SOURCE OF TRUTH: if the source repo ships a committed wiki
    (``docs/wiki/index.md``), render THAT into the Pages site without re-running
    the LLM. The published wiki is then byte-identical to the committed markdown
    that the combined fleet view also renders, so there is no per-publish drift
    (the page plan no longer gets re-invented at publish time). The committed
    markdown was already validated when it was generated + committed; the
    publish's own precommit / preflight / security gates re-scan it for secrets
    and operator-identity leakage before the orphan commit.

    Only when no committed wiki is present do we fall back to generating one
    (which requires the LLM backend), against the cleaned ``clone_dir`` under the
    canonical repo name (``persist=False`` keeps the temp clone from writing a
    ``clone.*`` cache)."""
    if (render.content_dir(clone_dir) / "index.md").exists():
        render.write_site(
            clone_dir,
            canonical_name,
            site=PAGES_SITE,
            base=pages_base(canonical_name, base_override),
        )
        return None
    ensure_audit_fresh(clone_dir, canonical_name)
    result = build_repo(clone_dir, canonical_name, persist=False, base_override=base_override, write=True)
    if not result.report.ok:
        bad = [p.slug for p in result.report.pages if p.unverifiable or p.has_secret]
        raise WikiError(f"wiki for {canonical_name} failed validation (pages: {', '.join(bad)}); refusing to publish")
    return result
