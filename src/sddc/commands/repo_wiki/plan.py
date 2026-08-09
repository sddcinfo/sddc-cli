"""Section-layout planner: propose the wiki's table of contents.

One LLM call turns the file roster (with roles + summaries + importance) into a
small set of numbered sections, each owning a subset of files. The result is the
``_plan.json`` the synthesizer fans out over. A deterministic directory-grouping
fallback keeps the engine working when the backend is down, so anchors/render/
validate can be exercised offline.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from sddc.commands.repo_audit import llm

from .ground import Grounding

# Bounds mirror a wiki.toml [ingest.repo]: a readable wiki, not one page per
# file. The planner is told to stay inside these.
MAX_SECTIONS = 14
MIN_SECTIONS = 3
_ROSTER_CAP = 140  # files described to the planner (top-importance first)
_SLUG_RE = re.compile(r"[^a-z0-9-]+")


@dataclass
class Section:
    slug: str  # "01-architecture"
    title: str
    focus: str
    files: list[str] = field(default_factory=list)


@dataclass
class WikiPlan:
    project: str
    overview_focus: str
    sections: list[Section] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(
            {
                "project": self.project,
                "overview_focus": self.overview_focus,
                "sections": [asdict(s) for s in self.sections],
            },
            indent=2,
        )

    @classmethod
    def from_obj(cls, obj: dict) -> WikiPlan:
        secs = [
            Section(
                slug=str(s.get("slug", "")),
                title=str(s.get("title", "")),
                focus=str(s.get("focus", "")),
                files=[str(f) for f in (s.get("files") or [])],
            )
            for s in (obj.get("sections") or [])
        ]
        return cls(
            project=str(obj.get("project", "")), overview_focus=str(obj.get("overview_focus", "")), sections=secs
        )


_LEAD_NUM_RE = re.compile(r"^\d+-")


def _slug(value: str, idx: int) -> str:
    # Strip any leading NN- so a stem that is already numbered (fallback, or an
    # LLM that ignored "no number") is not double-prefixed.
    stem = _LEAD_NUM_RE.sub("", value.strip())
    base = _SLUG_RE.sub("-", stem.lower()).strip("-") or "section"
    return f"{idx:02d}-{base}"[:48]


_PLANNER_PROMPT = """You are planning a code-architecture wiki for the repository "{name}".

Below is the file roster with each file's role and a short summary, most-central
files first. Group them into a clear, reader-friendly table of contents.

Rules:
- Between {mins} and {maxs} sections. Fewer, cohesive sections beat many tiny ones.
- The FIRST section MUST be the architecture overview (slug stem "architecture").
- Group by subsystem / responsibility, not by directory mechanics.
- Assign every important file to exactly one section (minor/config files may be omitted).
- "focus" is one sentence telling the writer what that section must explain.

Return ONLY a JSON object, no prose, no markdown fence:
{{"project": "{name}",
  "overview_focus": "<one sentence: what the landing page should convey>",
  "sections": [{{"title": "<Title Case>", "slug": "<kebab stem, no number>",
                 "focus": "<one sentence>", "files": ["<path>", ...]}}]}}

ROSTER:
{roster}
"""


def _roster_text(g: Grounding) -> str:
    lines = []
    for f in g.files[:_ROSTER_CAP]:
        role = f.role or f.lang
        summ = (f.summary or "").replace("\n", " ")[:160]
        lines.append(f"- {f.path} | {role} | {summ}")
    return "\n".join(lines)


def _normalize(plan: WikiPlan, g: Grounding) -> WikiPlan:
    """Number slugs, drop unknown file paths, guarantee an overview first."""
    known = set(g.by_path())
    seen: set[str] = set()
    out: list[Section] = []
    for i, s in enumerate(plan.sections, 1):
        stem = s.slug or s.title
        slug = _slug(stem, i)
        if slug in seen:
            slug = _slug(f"{stem}-{i}", i)
        seen.add(slug)
        files = [f for f in s.files if f in known]
        out.append(Section(slug=slug, title=s.title or stem.title(), focus=s.focus, files=files))
    plan.sections = out[:MAX_SECTIONS]
    plan.project = plan.project or g.name
    return plan


def _fallback(g: Grounding) -> WikiPlan:
    """Directory-grouped plan when the planner LLM is unavailable."""
    groups: dict[str, list[str]] = {}
    for f in g.files:
        parts = Path(f.path).parts
        key = parts[0] if len(parts) > 1 else "root"
        groups.setdefault(key, []).append(f.path)
    # Plain (un-numbered) stems; _normalize assigns the NN- prefix.
    sections = [
        Section(
            slug="architecture",
            title="Architecture",
            focus="Overall structure and how the major parts fit together.",
            files=[],
        )
    ]
    for key, files in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        if len(sections) >= MAX_SECTIONS:
            break
        sections.append(
            Section(
                slug=key,
                title=key.replace("-", " ").replace("_", " ").title(),
                focus=f"What lives under {key}/ and what it does.",
                files=files,
            )
        )
    return WikiPlan(
        project=g.name, overview_focus=f"What {g.name} is and how its pieces fit together.", sections=sections
    )


def planner_prompt_hash() -> str:
    """Hash of the planner prompt template (re-keys the plan cache on change)."""
    import hashlib

    return hashlib.sha256(_PLANNER_PROMPT.encode()).hexdigest()[:16]


def make_plan(g: Grounding, *, use_llm: bool = True, prior: WikiPlan | None = None) -> WikiPlan:
    if prior is not None and prior.sections:
        # Anchored regeneration: reuse the committed plan's structure so the page
        # set stays stable across rebuilds (no re-invented sections). _normalize
        # re-numbers slugs and drops file paths that no longer exist. Pass
        # prior=None (from-scratch) to let the planner restructure.
        return _normalize(prior, g)
    fb = _normalize(_fallback(g), g)  # deterministic directory grouping (cheap)
    if not (use_llm and llm.backend_available()):
        return fb
    prompt = _PLANNER_PROMPT.format(name=g.name, mins=MIN_SECTIONS, maxs=MAX_SECTIONS, roster=_roster_text(g))
    try:
        raw = llm.chat(prompt, max_tokens=4000)
    except Exception:
        return fb
    obj = _extract_obj(raw)
    if not obj or not obj.get("sections"):
        return fb
    plan = _normalize(WikiPlan.from_obj(obj), g)
    # Safeguard against a degenerate LLM plan (e.g. a lone "architecture" section
    # for a multi-directory repo - observed on autoswe): when the model
    # under-sections a repo, prefer the directory grouping, which covers it more
    # completely. Only kicks in below the floor, so good LLM plans are untouched.
    if len(plan.sections) < MIN_SECTIONS and len(fb.sections) > len(plan.sections):
        return fb
    return plan


def _extract_obj(raw: str) -> dict | None:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0]
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        obj = json.loads(raw[start : end + 1])
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None
