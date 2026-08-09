"""House line-count ceiling check (fast, deterministic, no AI).

The audit's ``scan`` flags ``oversized-file`` as a tracked finding, but that
path is AI-cached and slow. This module is the cheap, hermetic counterpart used
to *enforce* the ceiling in the commit / push / CI gate: it reuses the audit's
own file classification (:mod:`walk` -> ``auditable_files`` + ``CODE_LANGS``)
and the same ``n_lines = len(text.splitlines())`` count as ``scan``, so a file
the gate rejects is exactly a file the audit would flag.

Hand-authored code only: generated lockfiles, binaries, data, config and docs
are excluded by ``walk`` / by ``CODE_LANGS``. There is no allowlist -- any code
file over the ceiling fails, with no grandfathering of existing offenders.
"""

from __future__ import annotations

from pathlib import Path

from . import store, walk


def offenders(root: Path) -> list[tuple[str, int]]:
    """Return ``[(relpath, n_lines), ...]`` for code files over the ceiling.

    Sorted worst-first. Empty list means the repo is under the ceiling.
    """
    out: list[tuple[str, int]] = []
    for rel in walk.auditable_files(root):
        if walk.lang_of(rel) not in walk.CODE_LANGS:
            continue
        text = walk.read_text(root, rel)
        if not text:
            continue
        n_lines = len(text.splitlines())
        if n_lines > store.MAX_FILE_LINES:
            out.append((rel, n_lines))
    return sorted(out, key=lambda t: (-t[1], t[0]))
