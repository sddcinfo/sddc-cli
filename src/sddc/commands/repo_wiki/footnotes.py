"""Render-time citation transform: inline ``[src: ...]`` -> hover code chips.

The synthesizer emits verbose, fully verifiable citations inline
(``[src: path@sha#La-b:tag]``). Those are great for validation but noisy to read.
This transform - applied only when writing the page to disk, AFTER validation has
verified every citation - rewrites each into a tiny superscript number. Hovering
(or tapping) the number pops a floating card showing the exact source lines,
rendered INSIDE the wiki (no GitHub round-trip; the local build SHA never exists
in the public repo anyway). Mirrors a DeepWiki-style hover-preview reading
experience. The hover behaviour is a small script injected via the Starlight
scaffold (``astro.config.mjs``); this module emits the chips + the hidden
per-source code blocks they reference.

Duplicate citations to the same range collapse to one numbered source. The full
machine-readable reference stays in a ``data-cite`` attribute so the on-disk page
remains verifiable.

A citation :mod:`anchors` could not parse (even after its own normalization
pass) reaches here as a literal ``[src: ...]`` bracket, never converted to a
chip. Shipping that raw marker into the page would look like a broken feature,
not prose, so :func:`transform` strips any leftover marker before the hidden
source blocks are appended - the same fail-dropped philosophy :mod:`diagrams`
applies to a d2 block that fails to render.
"""

from __future__ import annotations

import html
import re

from sddc.commands.repo_audit import redact, walk

from . import anchors

_PREVIEW_MAX_LINES = 40


# Match a citation plus any single space before it, so a dropped (deduped) chip
# does not leave a stray space before the punctuation.
_RUN_RE = re.compile(r" ?" + anchors._FULL_RE.pattern)

# Any bracket the transform above did not consume is unparseable leftover,
# never a citation the reader should see. Confined to one line, same as
# anchors._MARKER_RE - a citation is never written across a line break.
_STRAY_RE = re.compile(r"\[src:[^\]\n]*\]")
# Split on fenced code blocks so the stray-marker strip walks around them
# (never edits example code, only prose) rather than through them.
_FENCE_SPLIT_RE = re.compile(r"(```.*?```)", re.DOTALL)
_DOUBLE_SPACE_RE = re.compile(r" {2,}")
_SPACE_BEFORE_PUNCT_RE = re.compile(r" ([.,;:)])")


def _strip_stray(text: str) -> tuple[str, int]:
    """Remove leftover literal ``[src: ...]`` markers, tidying orphaned spacing.

    Fenced code blocks are skipped entirely - a marker-shaped string quoted
    verbatim inside one (e.g. this very module's own docstrings/regexes, when
    cited) is source text, not a parse failure, and must not be touched.
    """
    stripped = 0
    parts = _FENCE_SPLIT_RE.split(text)
    for i, part in enumerate(parts):
        if i % 2 == 1:  # odd indices are the fenced blocks captured by the group
            continue
        n = len(_STRAY_RE.findall(part))
        if not n:
            continue
        stripped += n
        part = _STRAY_RE.sub("", part)
        # Collapse doubled spacing BEFORE trimming space-before-punctuation: a
        # marker sitting between two words often leaves two adjacent orphaned
        # spaces, and only one of them borders the punctuation.
        part = _DOUBLE_SPACE_RE.sub(" ", part)
        parts[i] = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", part)
    return "".join(parts), stripped


def transform(body: str, root, sha12: str) -> tuple[str, int]:
    """Rewrite inline citations to hover chips + append hidden source blocks.

    Consecutive citations to the SAME source collapse to a single chip (the LLM
    often cites the same file at the end of several sentences in a row); the chip
    reappears only when the cited source changes. Returns ``(new_body, stripped)``
    where ``stripped`` is the count of leftover unparseable ``[src: ...]``
    markers removed (see :func:`_strip_stray`)."""
    order: list[tuple[str, int, int, str]] = []
    num: dict[tuple[str, int, int, str], int] = {}
    prev: list[tuple | None] = [None]

    def _repl(m: re.Match[str]) -> str:
        key = (m[1], int(m[3]), int(m[4]), m[5])
        if key not in num:
            order.append(key)
            num[key] = len(order)
        if prev[0] == key:
            return ""  # collapse a run of the same source (also drops the space)
        prev[0] = key
        n = num[key]
        return f' <sup class="cite" data-ref="cite-src-{n}" title="{m[1]} L{m[3]}-{m[4]}">{n}</sup>'

    new_body = _RUN_RE.sub(_repl, body)
    # Strip leftover markers BEFORE the hidden source blocks are appended below,
    # so the strip never has to reason about (or risk touching) that HTML - the
    # code previews it embeds can legitimately contain a literal `[src: ...]`
    # substring (e.g. quoting this module's own source).
    new_body, stripped = _strip_stray(new_body)
    if not order:
        return new_body, stripped

    blocks = ['<div class="cite-sources" hidden>']
    cache: dict[str, str] = {}
    for key in order:
        path, start, end, tag = key
        n = num[key]
        if path not in cache:
            cache[path] = walk.read_text(root, path) or ""
        lines = cache[path].split("\n")
        shown = lines[start - 1 : end][:_PREVIEW_MAX_LINES]
        total = end - start + 1
        count = f" (showing {len(shown)} of {total})" if total > len(shown) else ""
        # Scrub operator identity from cited excerpts. A citation may quote a
        # detection-rule file (e.g. autoswe's public-readiness rubric), which
        # legitimately contains the very hostname/path patterns it guards
        # against; without this the published wiki re-leaks them and trips the
        # publish-time preflight gate.
        # Keep the preview on ONE physical line: encode newlines as &#10; (which
        # <pre> still renders as line breaks). A literal blank line inside this
        # raw-HTML block would terminate the CommonMark HTML block, leaking the
        # following code lines (e.g. shell "# comment" lines) as markdown headings
        # into the page body AND its "On this page" table of contents.
        code = html.escape("\n".join(redact.redact_citation_line(ln) for ln in shown)).replace("\n", "&#10;")
        blocks.append(f'<div class="cite-src" id="cite-src-{n}" data-cite="{path}@{sha12}#L{start}-{end}:{tag}">')
        blocks.append(f'<div class="cite-src-hd">{html.escape(path)} L{start}-{end}{count}</div>')
        blocks.append(f"<pre><code>{code}</code></pre>")
        blocks.append("</div>")
    blocks.append("</div>")
    return new_body.rstrip() + "\n\n" + "\n".join(blocks) + "\n", stripped
