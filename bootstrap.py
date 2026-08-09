#!/usr/bin/env python3
"""Install sddc-cli editable (dev+test) and wire the git hooks."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main() -> int:
    subprocess.run([sys.executable, "-m", "pip", "install", "-e", f"{ROOT}[dev,test]", "--quiet"], check=True)
    subprocess.run(["git", "-C", str(ROOT), "config", "core.hooksPath", ".githooks"], check=True)
    print("sddc-cli installed; hooks wired. Work on dev; PR dev → main.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
