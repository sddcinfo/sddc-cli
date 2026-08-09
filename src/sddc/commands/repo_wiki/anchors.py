"""Verifiable source citations for wiki pages.

A citation pins a claim to an exact line range of an exact file at the build
commit:

    [src: src/foo/bar.py@a1b2c3d4e5f6#L120-180:9f3a1c20]

* ``a1b2c3d4e5f6`` - 12-char abbreviated commit SHA (the whole wiki is built at
  one commit, so every citation shares it).
* ``L120-180`` - 1-indexed inclusive line range in the file.
* ``9f3a1c20`` - 8-char sha256 prefix of the exact bytes of those lines.

The model never invents the tag. During synthesis it cites with a tag-less token
(``[src: path:L120-180]``) chosen from the anchors we hand it; :func:`expand`
rewrites that into the full form by re-deriving the tag from the tree. Then
:func:`verify` independently re-derives the tag again at validation time - so a
citation whose range/bytes do not exist (a hallucinated or drifted reference)
fails closed.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

# Lines per anchor window. Coarse enough to keep the anchor list small in the
# synthesis prompt, fine enough that a citation points at a meaningful span.
ANCHOR_WINDOW = 120


def line_tag(lines: list[str], start: int, end: int) -> str:
    """8-char sha256 prefix of the exact bytes of ``lines[start-1:end]``."""
    chunk = "\n".join(lines[start - 1 : end])
    return hashlib.sha256(chunk.encode("utf-8")).hexdigest()[:8]


@dataclass(frozen=True)
class Anchor:
    path: str
    start: int  # 1-indexed inclusive
    end: int
    tag: str

    @property
    def token(self) -> str:
        """Tag-less reference the model cites with (visible in its context)."""
        return f"{self.path}:L{self.start}-{self.end}"

    def citation(self, sha12: str) -> str:
        return f"[src: {self.path}@{sha12}#L{self.start}-{self.end}:{self.tag}]"


def anchors_for(path: str, text: str, window: int = ANCHOR_WINDOW) -> list[Anchor]:
    """Window a file into contiguous anchors covering every line."""
    lines = text.split("\n")
    n = len(lines)
    out: list[Anchor] = []
    start = 1
    while start <= n:
        end = min(start + window - 1, n)
        out.append(Anchor(path, start, end, line_tag(lines, start, end)))
        start = end + 1
    return out


# Full citation form, e.g. [src: a/b.py@a1b2c3d4e5f6#L1-120:9f3a1c20]
_FULL_RE = re.compile(r"\[src:\s*([^@\]\s]+)@([0-9a-f]{7,40})#L(\d+)-(\d+):([0-9a-f]{8})\]")
# Tag-less form the model emits, e.g. [src: a/b.py:L1-120]
_BARE_RE = re.compile(r"\[src:\s*([^:\]\s]+):L(\d+)-(\d+)\]")

# Loose marker shape used only by the normalization pre-pass: any `[src: ...]`
# bracket, whatever its contents, so recoverable variants can be inspected before
# the strict _BARE_RE pass runs. Confined to one line - a citation is never
# written across a line break.
_MARKER_RE = re.compile(r"\[src:\s*([^\]\n]*)\]")
# path:ranges shape after any prefix repair, e.g. "a/b.py:L1-30" or
# "a/b.py:L13, L50-52". Path is colon-free (a real file path never has one).
_MARKER_BODY_RE = re.compile(r"^(?P<path>[^\s:]+):(?P<ranges>L\d+(?:-\d+)?(?:\s*,\s*L\d+(?:-\d+)?)*)$")
_RANGE_ITEM_RE = re.compile(r"L(\d+)(?:-(\d+))?")
# The doubled-prefix typo: `[src: src: a/b.py:...]`, where the second `src:`
# should have read `src/` (a path separator, not a repeated label).
_DOUBLED_PREFIX = "src: "


def _normalize(body: str, by_token: dict[str, Anchor]) -> str:
    """Repair recoverable bare-cite variants into the strict ``_BARE_RE`` form.

    The model sometimes emits citation syntax ``_BARE_RE`` does not accept:

    * a comma-joined list of ranges (``path:L13, L50-52``), split into one
      bracket per range;
    * a single line number with no dash (``path:L130``), widened to ``L130-130``;
    * a doubled ``src:`` prefix (``[src: src: a/b.py:...]``) where the second
      ``src:`` was meant as the path separator ``src/`` - repaired ONLY when the
      resulting path is a known anchor, so this never invents a path.

    Anything else is left untouched (returned verbatim) so it falls through to
    the render-time stray-marker strip instead of shipping a guessed reference.
    """
    known_paths = {a.path for a in by_token.values()}

    def _sub(m: re.Match[str]) -> str:
        content = m[1].strip()
        path_part = content
        if content.startswith(_DOUBLED_PREFIX):
            candidate = "src/" + content[len(_DOUBLED_PREFIX) :]
            repaired = _MARKER_BODY_RE.match(candidate)
            if not repaired or repaired["path"] not in known_paths:
                return m[0]  # not the doubled-prefix typo; leave it for the strip
            path_part = candidate
        marker = _MARKER_BODY_RE.match(path_part)
        if not marker:
            return m[0]
        path = marker["path"]
        items = []
        for piece in marker["ranges"].split(","):
            rm = _RANGE_ITEM_RE.fullmatch(piece.strip())
            if not rm:
                return m[0]  # malformed range item, leave the whole marker alone
            start, end = rm[1], rm[2] or rm[1]
            items.append(f"[src: {path}:L{start}-{end}]")
        return " ".join(items)

    return _MARKER_RE.sub(_sub, body)


def parse_full(text: str) -> list[tuple[str, str, int, int, str]]:
    """Return ``(path, sha12, start, end, tag)`` for every full citation."""
    return [(m[1], m[2], int(m[3]), int(m[4]), m[5]) for m in _FULL_RE.finditer(text)]


def expand(body: str, sha12: str, by_token: dict[str, Anchor]) -> tuple[str, int]:
    """Rewrite tag-less ``[src: path:La-b]`` tokens into full citations.

    Runs the :func:`_normalize` repair pass first, so a comma-joined range list,
    a single-line ref, or a doubled ``src:`` prefix gets one shot at becoming
    strict form before the real match. When a token misses the exact-window
    lookup, it falls back to the narrowest known anchor for the same path whose
    window fully contains the cited range (ties broken by earliest start) - the
    model often cites a precise sub-range of a wider anchor it was actually
    shown, and that anchor is still one we handed out, so emitting it stays
    fail-closed. Returns ``(rewritten_body, dropped)``. A token that matches no
    known anchor, exact or containing, is dropped (its citation removed) and
    counted (normalized ranges count individually, one drop per unresolved
    sub-range), so a hallucinated reference never reaches a published page
    wearing a real-looking tag.
    """
    body = _normalize(body, by_token)
    dropped = 0

    by_path: dict[str, list[Anchor]] = {}
    for anc in by_token.values():
        by_path.setdefault(anc.path, []).append(anc)
    for ancs in by_path.values():
        ancs.sort(key=lambda a: (a.end - a.start, a.start))

    def _sub(m: re.Match[str]) -> str:
        nonlocal dropped
        path, start, end = m[1], int(m[2]), int(m[3])
        anc = by_token.get(f"{path}:L{start}-{end}")
        if anc is None:
            anc = next(
                (c for c in by_path.get(path, ()) if c.start <= start and end <= c.end),
                None,
            )
        if anc is None:
            dropped += 1
            return ""
        return anc.citation(sha12)

    return _BARE_RE.sub(_sub, body), dropped


def verify(text: str, start: int, end: int, tag: str) -> bool:
    """True if re-deriving the tag from ``text`` reproduces ``tag``."""
    lines = text.split("\n")
    if start < 1 or end < start or end > len(lines):
        return False
    return line_tag(lines, start, end) == tag
