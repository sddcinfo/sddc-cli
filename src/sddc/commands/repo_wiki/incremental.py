"""Incremental rebuild: reuse the section plan + already-synthesized pages.

A commit usually changes a few files. Re-planning + re-synthesizing every section
on each commit is wasteful and, for a 1200-file repo, OOM-prone. This caches:

* the section **plan**, keyed on the planner's INPUT (file list + each file's role
  + summary + importance ordering + prompt + model) - so a summary/centrality
  shift re-plans, not just an added file; and
* each rendered **page**, keyed on its full synthesis INPUT (repo, slug, title,
  focus, ordered assigned files + their shas, prompt template, model) - the
  overview keyed separately since its prompt + source rules differ.

A rebuild re-plans only when the planner input changed and re-synthesizes only the
pages whose inputs changed. Both caches are gitignored scratch under
``store.full_cache_dir()``. Reusing a page is always citation-safe: a page is only
cached while its source files are unchanged, so its line-anchored citations still
verify against the tree (the commit sha in the citation is a non-verifying label).
"""

from __future__ import annotations

import hashlib
import json

from sddc.commands.repo_audit import llm, store, walk

from . import plan as plan_mod
from . import synth
from .ground import Grounding
from .plan import WikiPlan
from .synth import Page

_OVERVIEW_TOP = 8  # mirror synth.synth_overview's source selection


def _sha(*parts: object) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(repr(p).encode("utf-8"))
    return h.hexdigest()[:32]


def _model_id() -> str:
    return llm.model_id() if llm.backend_available() else llm._FALLBACK_MODEL


def _file_shas(g: Grounding, paths: list[str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for p in paths:
        try:
            out.append((p, walk.sha256_of(g.root, p)))
        except OSError:
            out.append((p, ""))
    return out


# ── plan cache (keyed on the planner input) ────────────────────
def planner_input_hash(g: Grounding, model: str) -> str:
    roster = [(f.path, f.role, f.summary, f.importance) for f in g.files]
    return _sha(g.name, roster, plan_mod.planner_prompt_hash(), model)


def _plan_path(repo: str):
    return store.full_cache_dir() / f"{repo}.plan.json"


def load_plan(repo: str, want_hash: str) -> WikiPlan | None:
    fp = _plan_path(repo)
    if not fp.exists():
        return None
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except json.JSONDecodeError, OSError:
        return None
    if data.get("input_hash") != want_hash:
        return None
    return WikiPlan.from_obj(data.get("plan", {}))


def save_plan(repo: str, plan: WikiPlan, input_hash: str) -> None:
    fp = _plan_path(repo)
    fp.parent.mkdir(parents=True, exist_ok=True)
    payload = {"input_hash": input_hash, "plan": json.loads(plan.to_json())}
    fp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


# ── page cache (keyed on the full synthesis input) ─────────────
def _section_key(g: Grounding, section, model: str) -> str:
    return _sha(
        g.name,
        "section",
        section.slug,
        section.title,
        section.focus,
        _file_shas(g, section.files),
        synth.section_prompt_hash(),
        model,
    )


def _overview_key(g: Grounding, plan: WikiPlan, model: str) -> str:
    top = [f.path for f in g.files[:_OVERVIEW_TOP]]
    if g.readme and "README.md" not in top:
        top = ["README.md", *top]
    return _sha(g.name, "overview", plan.overview_focus, _file_shas(g, top), synth.overview_prompt_hash(), model)


def _pages_path(repo: str):
    return store.full_cache_dir() / f"{repo}.pages.jsonl"


def _load_page_cache(repo: str) -> dict[str, Page]:
    fp = _pages_path(repo)
    if not fp.exists():
        return {}
    out: dict[str, Page] = {}
    for line in fp.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        out[d["key"]] = Page(
            slug=d["slug"], title=d["title"], body=d["body"], sources=d.get("sources", []), dropped=d.get("dropped", 0)
        )
    return out


def _save_page_cache(repo: str, by_key: dict[str, Page]) -> None:
    fp = _pages_path(repo)
    fp.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {"key": k, "slug": p.slug, "title": p.title, "body": p.body, "sources": p.sources, "dropped": p.dropped},
            sort_keys=True,
        )
        for k, p in by_key.items()
    ]
    fp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def build(g: Grounding, by_file, by_token, *, use_llm: bool = True) -> tuple[WikiPlan, list[Page], dict]:
    """Incremental plan + synth. Returns (plan, pages, stats{reused,synthed})."""
    model = _model_id()
    p_hash = planner_input_hash(g, model)
    plan = load_plan(g.name, p_hash)
    if plan is None:
        plan = plan_mod.make_plan(g, use_llm=use_llm)
        save_plan(g.name, plan, p_hash)

    cache = _load_page_cache(g.name)
    fresh: dict[str, Page] = {}
    pages: list[Page] = []
    reused = synthed = 0

    ov_key = _overview_key(g, plan, model)
    if ov_key in cache:
        ov = cache[ov_key]
        reused += 1
    else:
        ov = synth.synth_overview(g, plan, by_file, by_token)
        synthed += 1
    fresh[ov_key] = ov
    pages.append(ov)

    for section in plan.sections:
        key = _section_key(g, section, model)
        if key in cache:
            page = cache[key]
            reused += 1
        else:
            page = synth.synth_section(g, section, by_file, by_token)
            synthed += 1
        fresh[key] = page
        pages.append(page)

    _save_page_cache(g.name, fresh)
    return plan, pages, {"reused": reused, "synthed": synthed}
