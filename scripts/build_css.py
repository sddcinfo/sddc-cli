#!/usr/bin/env python3
"""Build the admin console's console.css from Tailwind v4 sources - offline.

The :4443 console ships TWO stylesheets: ``admin.css`` (the vendored
net-daemon Tailwind build, never hand-edited) and ``console.css`` (the
console-specific layout: the card grid, the mode panel, the k3s topology,
the header alignment). ``console.css`` is AUTHORED under
``src/sddc/admin_console/static/css/src/`` and COMPILED by the pinned
Tailwind v4 standalone CLI (``scripts/install_tailwind.py``) to the committed
``src/sddc/admin_console/static/css/console.css`` that the shell links.

The source compiles UNLAYERED plain rules on purpose: console.css overrides
the vendored admin.css by cascade order (it loads second), and wrapping the
rules in Tailwind's @layer would drop them below admin.css's unscoped rules.
Tailwind still gives us the toolchain: import resolution across the
``src/partials`` files, minification, and a reproducible artifact for the
drift gate.

Two modes:

  --mode build (default)
      Compile src/console.css -> the committed console.css. Mutates the tree.

  --mode check
      Compile into .build-cache/css-check/ and byte-compare against the
      committed file. Exits 1 on drift (stale committed artifact), 0 clean.
      Never mutates the tree. Run by CI and available to hooks.

Usage:
  python3 scripts/build_css.py
  python3 scripts/build_css.py --mode check
"""

from __future__ import annotations

import argparse
import filecmp
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TAILWIND = REPO_ROOT / ".tools" / "tailwindcss"
CSS_DIR = REPO_ROOT / "src" / "sddc" / "admin_console" / "static" / "css"
ENTRY = CSS_DIR / "src" / "console.css"
OUTPUT = CSS_DIR / "console.css"
CHECK_DIR = REPO_ROOT / ".build-cache" / "css-check"


def _compile(dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [str(TAILWIND), "--input", str(ENTRY), "--output", str(dest), "--minify"],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if proc.returncode != 0:
        sys.exit(f"tailwindcss failed (exit {proc.returncode}):\n{proc.stderr.strip()[:2000]}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=("build", "check"), default="build")
    args = parser.parse_args()

    if not ENTRY.exists():
        print(f"no CSS source at {ENTRY.relative_to(REPO_ROOT)}; nothing to do", file=sys.stderr)
        return 0
    if not TAILWIND.exists():
        sys.exit(
            f"tailwind binary missing at {TAILWIND.relative_to(REPO_ROOT)}; run: python3 scripts/install_tailwind.py"
        )

    if args.mode == "build":
        _compile(OUTPUT)
        print(f"built {OUTPUT.relative_to(REPO_ROOT)}", file=sys.stderr)
        return 0

    candidate = CHECK_DIR / "console.css"
    _compile(candidate)
    if not OUTPUT.exists():
        print(f"DRIFT: committed {OUTPUT.relative_to(REPO_ROOT)} is missing", file=sys.stderr)
        return 1
    if not filecmp.cmp(candidate, OUTPUT, shallow=False):
        print(
            f"DRIFT: {OUTPUT.relative_to(REPO_ROOT)} is stale; run scripts/build_css.py and commit the result",
            file=sys.stderr,
        )
        return 1
    print("css check: clean", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
