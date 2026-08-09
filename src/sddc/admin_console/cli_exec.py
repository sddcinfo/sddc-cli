"""Read-only CLI execution helpers for status cards.

Status reads shell out to ``... --json`` and parse the result. Mutating actions
do NOT use this; they go through the durable job runner (:mod:`.jobs`).
"""

from __future__ import annotations

import json
import subprocess


class CliError(RuntimeError):
    """A status shell-out failed or returned non-JSON."""


def run_json(argv: list[str], *, timeout: int = 15) -> dict:
    """Run a read-only ``--json`` status command and parse stdout as a dict."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CliError(str(exc)[:200]) from exc
    if proc.returncode != 0:
        raise CliError(proc.stderr.strip()[:300] or f"exit {proc.returncode}")
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        raise CliError(f"non-JSON output: {proc.stdout[:120]}") from exc
    if not isinstance(data, dict):
        raise CliError("expected a JSON object")
    return data
