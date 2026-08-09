"""Render D2 diagrams to inline SVG at build time.

The synthesizer emits ```d2 ... ``` fenced blocks; this renders each to a
self-contained SVG via the `d2` CLI and inlines it into the page. Two wins over
client-side mermaid: (1) no diagram runtime ships to the browser, and (2) a
malformed diagram never reaches a published page - it is dropped at build, not
rendered as an inline parse error. D2 also produces cleaner SVG and tolerates
special characters (e.g. parentheses) in labels, which is exactly what broke the
mermaid output.

The `d2` binary is needed only where `sddc repo wiki build` runs (resolved from
PATH or ~/go/bin); the published site is plain SVG, so CI needs no d2.
"""

from __future__ import annotations

import base64
import functools
import re
import shutil
import subprocess
from pathlib import Path

_D2_FENCE = re.compile(r"```d2[ \t]*\n(.*?)```", re.DOTALL)
# theme 0 (neutral) for light, 200 (dark mauve) for dark; d2 embeds both and
# switches on prefers-color-scheme, matching Starlight's theme toggle.
_D2_FLAGS = ["--theme", "0", "--dark-theme", "200", "--pad", "20", "--layout", "dagre"]

# Pinned for reproducibility (`ensure_d2` installs exactly this). Bump deliberately.
_D2_MODULE = "oss.terrastruct.com/d2"
_D2_VERSION = "v0.7.1"


@functools.lru_cache(maxsize=1)
def _go_bin_dir() -> Path | None:
    go = shutil.which("go")
    if not go:
        return None
    try:
        gobin = subprocess.run([go, "env", "GOBIN"], capture_output=True, text=True, timeout=10, check=False)
        gopath = subprocess.run([go, "env", "GOPATH"], capture_output=True, text=True, timeout=10, check=False)
    except OSError, subprocess.SubprocessError:
        return None
    if gobin.stdout.strip():
        return Path(gobin.stdout.strip())
    if gopath.stdout.strip():
        return Path(gopath.stdout.strip()) / "bin"
    return None


def _d2_bin() -> str | None:
    found = shutil.which("d2")
    if found:
        return found
    for d in (_go_bin_dir(), Path.home() / "go" / "bin"):
        if d and (d / "d2").exists():
            return str(d / "d2")
    return None


def available() -> bool:
    return _d2_bin() is not None


def ensure_d2() -> str | None:
    """Idempotently install the pinned d2 (via ``go install``) if absent.

    Returns the binary path, or None if d2 cannot be made available (no go, no
    network). Short-circuits when d2 is already present, so a normal build does no
    work. This is the codified, repeatable install - never `go install` by hand."""
    existing = _d2_bin()
    if existing:
        return existing
    go = shutil.which("go")
    if not go:
        return None
    try:
        subprocess.run([go, "install", f"{_D2_MODULE}@{_D2_VERSION}"], capture_output=True, timeout=600, check=False)
    except OSError, subprocess.SubprocessError:
        return None
    return _d2_bin()


def to_svg(source: str) -> str | None:
    """Render one D2 document to an SVG string, or None if it fails to render."""
    binary = _d2_bin()
    if not binary or not source.strip():
        return None
    try:
        proc = subprocess.run(
            [binary, *_D2_FLAGS, "-", "-"],
            input=source.encode("utf-8"),
            capture_output=True,
            timeout=60,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    svg = proc.stdout.decode("utf-8", "replace")
    i = svg.find("<svg")
    return svg[i:] if i != -1 else None  # drop any XML/doctype preamble


def render(md: str) -> tuple[str, int, int]:
    """Replace ```d2``` blocks with inline SVG. Returns (md, rendered, dropped).

    A block that fails to render (bad syntax, or no d2 binary) is removed rather
    than left to error on the page."""
    counts = {"ok": 0, "drop": 0}

    def _sub(m: re.Match[str]) -> str:
        svg = to_svg(m.group(1))
        if svg is None:
            counts["drop"] += 1
            return ""
        counts["ok"] += 1
        # Embed as an <img> data URI, NOT inline SVG: d2 emits a standalone,
        # interactive SVG (its own <style>, zoom toolbar, background). Inlined into
        # the page DOM those styles leak and it renders as a black box; as an <img>
        # the SVG is an isolated document - no style/script leakage, just the clean
        # static diagram (which is exactly d2's standalone use case).
        b64 = base64.b64encode(svg.encode("utf-8")).decode("ascii")
        return f'<figure class="diagram"><img alt="diagram" src="data:image/svg+xml;base64,{b64}" /></figure>\n'

    out = _D2_FENCE.sub(_sub, md)
    return out, counts["ok"], counts["drop"]
