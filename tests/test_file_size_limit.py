"""Hard control: NO first-party source file may exceed 1000 lines.

Enforced going forward by the normal test run - `.githooks/pre-push`
runs `scripts/ci_local.py` (which mirrors .github/workflows/tests.yml),
so any commit that grows a module past the limit fails CI/pre-push.
Keeping modules small is a deliberate architectural constraint: large
command modules are split into packages (see `sddc/commands/okd/`).
"""

from __future__ import annotations

from pathlib import Path

MAX_LINES = 1000
_SRC = Path(__file__).resolve().parent.parent / "src"

# Grandfathered tech debt: files that already exceeded the limit when
# this test was introduced. Each entry MUST link a follow-up task to
# split it. Do not add new entries - the goal is for this set to
# eventually empty out.
_GRANDFATHERED = {
    # linstor.py - Click-based command module, 1012 lines on dev. Split
    # blocked on a careful Click-group package refactor; not in scope
    # for the 2026-05-18 DAP install hardening PR.
    "src/sddc/commands/linstor.py",
}


def test_no_source_file_exceeds_1000_lines() -> None:
    offenders: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        rel = str(path.relative_to(_SRC.parent))
        if rel in _GRANDFATHERED:
            continue
        with path.open("rb") as fh:
            n = sum(1 for _ in fh)
        if n > MAX_LINES:
            offenders.append(f"{rel}: {n} lines")
    assert not offenders, (
        f"file(s) exceed the {MAX_LINES}-line hard limit - split into a package/modules:\n  " + "\n  ".join(offenders)
    )
