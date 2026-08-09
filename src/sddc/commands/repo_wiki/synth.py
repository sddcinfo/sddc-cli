"""Per-section synthesis: turn the plan + grounding into cited markdown pages.

Each section is one LLM call. The model is handed the assigned files' content,
windowed and labelled with tag-less citation tokens, and told to end every claim
with one of those tokens. :mod:`anchors` then rewrites the tokens into full,
verifiable citations. Sections are synthesized concurrently (each ``llm.chat``
self-throttles via ``wait_until_idle``), mirroring the audit's AI tier.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from sddc.commands.repo_audit import llm, walk

from . import anchors
from .ground import Grounding
from .plan import Section, WikiPlan

_SECTION_CTX_BYTES = 26_000  # per-section source budget handed to the model
_SECTION_MAX_TOKENS = 6_000
_OVERVIEW_MAX_TOKENS = 3_500
_CONCURRENCY = 8


@dataclass
class Page:
    slug: str
    title: str
    body: str
    sources: list[str] = field(default_factory=list)
    dropped: int = 0


_SECTION_PROMPT = """You are writing the "{title}" section of a code-architecture wiki for the \
repository "{name}". Write for an engineer reading the codebase for the first time.

SECTION FOCUS: {focus}

Requirements:
- Begin with a one-paragraph overview, then detailed subsections under ## headings.
- EVERY factual claim MUST end with a citation copied VERBATIM from the SOURCES \
below, in the form [src: <path>:L<a>-<b>]. Use only tokens shown; never invent one.
- When a diagram clarifies structure or control/data flow, include ONE ```d2``` \
diagram. D2 syntax: `a -> b: label` for an edge; `id: Human Label` to label a node; \
`group: {{ x -> y }}` to nest. Labels may contain spaces and parentheses. Keep it \
under ~18 nodes. Example:
```d2
cli: CLI Entrypoint
cli -> auth: authenticate
auth -> api: bearer token (OIDC)
api: REST Client
```
- Describe only what the sources show. Do not invent files, functions, or behavior.
- Do NOT write a top-level "# " title and do NOT write YAML frontmatter; start at prose.

SOURCES:
{context}
"""

_SECTION_REVISE_PROMPT = """You are REVISING the "{title}" section of a code-architecture wiki for \
the repository "{name}". A previous version of this page is given below; the codebase may have \
changed since it was written.

SECTION FOCUS: {focus}

UPDATE the existing page to accurately reflect the CURRENT code in SOURCES:
- KEEP content that is still accurate (preserve the existing wording where it is correct).
- CORRECT anything now stale or wrong; ADD coverage for relevant new behavior shown in SOURCES; \
REMOVE claims the SOURCES no longer support.
- RE-VALIDATE every citation against the CURRENT line numbers: each factual claim MUST end with a \
[src: <path>:L<a>-<b>] token copied VERBATIM from the SOURCES below. Drop any citation whose code \
no longer appears in SOURCES; never invent one.
- Keep at most ONE ```d2``` diagram; update it only if the structure changed.
- Describe only what the SOURCES show. Do not invent files, functions, or behavior.
- Do NOT write a top-level "# " title and do NOT write YAML frontmatter; start at prose.

CURRENT PAGE (revise this in place):
{prior}

SOURCES (current code):
{context}
"""

_OVERVIEW_PROMPT = """You are writing the landing page (index) of a code-architecture wiki for \
the repository "{name}".

GOAL: {focus}

Requirements:
- One or two intro paragraphs on what {name} is and does.
- ONE ```d2``` diagram of the major subsystems and how they connect. D2 syntax: \
`a -> b: label`; `id: Human Label`; `group: {{ x -> y }}`. Labels may contain spaces \
and parentheses. Example:
```d2
ui: UI Clients
ui -> api: requests
api: REST API
api -> db: reads/writes
```
- A short table of the subsystems with a one-line description each.
- EVERY factual claim MUST end with a VERBATIM [src: <path>:L<a>-<b>] token from the SOURCES.
- Do NOT write a top-level "# " title and do NOT write frontmatter; start at prose.
- Do NOT list the section links yourself; they are appended automatically.

SOURCES:
{context}
"""

_OVERVIEW_REVISE_PROMPT = """You are REVISING the landing page (index) of a code-architecture wiki \
for the repository "{name}". A previous version is given below; the codebase may have changed since.

GOAL: {focus}

UPDATE the existing landing page to reflect the CURRENT code in SOURCES:
- KEEP accurate content; CORRECT anything stale; keep the intro to one or two paragraphs.
- Keep ONE ```d2``` diagram of the major subsystems; update it only if the structure changed.
- RE-VALIDATE every citation: each factual claim MUST end with a VERBATIM [src: <path>:L<a>-<b>] \
token from the SOURCES; drop any whose code no longer appears there; never invent one.
- Do NOT write a top-level "# " title and do NOT write frontmatter; start at prose.
- Do NOT list the section links yourself; they are appended automatically.

CURRENT PAGE (revise this in place):
{prior}

SOURCES (current code):
{context}
"""


def _file_context(g: Grounding, paths: list[str], by_file: dict[str, list[anchors.Anchor]], budget: int) -> list[str]:
    """Render assigned files as anchor-labelled chunks within a byte budget."""
    blocks: list[str] = []
    used = 0
    facts = g.by_path()
    for path in paths:
        text = walk.read_text(g.root, path)
        if not text:
            continue
        fact = facts.get(path)
        head = f"\n### FILE: {path}" + (f"  ({fact.role})" if fact and fact.role else "")
        lines = text.split("\n")
        chunks = [head]
        for anc in by_file.get(path, []):
            body = "\n".join(lines[anc.start - 1 : anc.end])
            chunks.append(f"[src: {anc.token}]\n{body}")
        block = "\n".join(chunks)
        if used + len(block) > budget and blocks:
            break
        blocks.append(block)
        used += len(block)
        if used >= budget:
            break
    return blocks


def _synthesize(prompt: str, max_tokens: int, sha12: str, by_token: dict[str, anchors.Anchor]) -> tuple[str, int]:
    try:
        raw = llm.chat(prompt, max_tokens=max_tokens)
    except Exception:
        return "", 0
    body = raw.strip()
    if body.startswith("```") and body.endswith("```"):
        body = body.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    return anchors.expand(body, sha12, by_token)


def section_prompt_hash() -> str:
    """Hash of the section prompt template (re-keys cached section pages)."""
    import hashlib

    return hashlib.sha256(_SECTION_PROMPT.encode()).hexdigest()[:16]


def overview_prompt_hash() -> str:
    """Hash of the overview prompt template (re-keys the cached overview page)."""
    import hashlib

    return hashlib.sha256(_OVERVIEW_PROMPT.encode()).hexdigest()[:16]


def synth_section(
    g: Grounding,
    section: Section,
    by_file: dict[str, list[anchors.Anchor]],
    by_token: dict[str, anchors.Anchor],
    *,
    prior_body: str | None = None,
) -> Page:
    context = "".join(_file_context(g, section.files, by_file, _SECTION_CTX_BYTES))
    if prior_body and prior_body.strip():
        prompt = _SECTION_REVISE_PROMPT.format(
            title=section.title, name=g.name, focus=section.focus, prior=prior_body.strip(), context=context
        )
    else:
        prompt = _SECTION_PROMPT.format(title=section.title, name=g.name, focus=section.focus, context=context)
    body, dropped = _synthesize(prompt, _SECTION_MAX_TOKENS, g.sha12, by_token)
    cited = sorted({p for p, *_ in anchors.parse_full(body)})
    return Page(slug=section.slug, title=section.title, body=body, sources=cited, dropped=dropped)


def synth_overview(
    g: Grounding,
    plan: WikiPlan,
    by_file: dict[str, list[anchors.Anchor]],
    by_token: dict[str, anchors.Anchor],
    *,
    prior_body: str | None = None,
) -> Page:
    # The overview cites the most central files plus the README.
    top = [f.path for f in g.files[:8]]
    if g.readme and "README.md" not in top:
        top = ["README.md", *top]
    context = "".join(_file_context(g, top, by_file, _SECTION_CTX_BYTES))
    if prior_body and prior_body.strip():
        prompt = _OVERVIEW_REVISE_PROMPT.format(
            name=g.name, focus=plan.overview_focus, prior=prior_body.strip(), context=context
        )
    else:
        prompt = _OVERVIEW_PROMPT.format(name=g.name, focus=plan.overview_focus, context=context)
    body, dropped = _synthesize(prompt, _OVERVIEW_MAX_TOKENS, g.sha12, by_token)
    cited = sorted({p for p, *_ in anchors.parse_full(body)})
    return Page(slug="index", title=g.name, body=body, sources=cited, dropped=dropped)


def synth_all(
    g: Grounding,
    plan: WikiPlan,
    by_file: dict[str, list[anchors.Anchor]],
    by_token: dict[str, anchors.Anchor],
    *,
    priors: dict[str, str] | None = None,
) -> list[Page]:
    """Synthesize the overview + every section concurrently.

    ``priors`` maps page slug -> the prior RAW page body. When a prior is present
    for a page, the model REVISES + re-validates it against the current code
    instead of writing it from scratch (anchored regeneration)."""
    priors = priors or {}
    tasks = [lambda s=s: synth_section(g, s, by_file, by_token, prior_body=priors.get(s.slug)) for s in plan.sections]
    pages: list[Page] = []
    workers = max(1, min(_CONCURRENCY, len(tasks) + 1))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="wiki-synth") as ex:
        overview_fut = ex.submit(synth_overview, g, plan, by_file, by_token, prior_body=priors.get("index"))
        section_pages = list(ex.map(lambda t: t(), tasks))
        pages.append(overview_fut.result())
    pages.extend(section_pages)
    return pages
