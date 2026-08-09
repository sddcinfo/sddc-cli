"""Tests for the dependency version-freshness audit (`sddc repo audit deps`).

Network-free: exercises pin enumeration (pyproject / lock / Dockerfile / mise)
and the classify logic, including the hold -> held_stale escalation that is the
whole point of the holds mechanism.
"""

from __future__ import annotations

from pathlib import Path

from sddc.commands.repo_audit import deps


def _write(root: Path) -> None:
    (root / "pyproject.toml").write_text(
        "[project]\n"
        'name = "demo"\n'
        'dependencies = ["fastapi==0.136.1", "httpx>=0.28.1"]\n'
        "[project.optional-dependencies]\n"
        'dev = ["ruff==0.15.12"]\n'
    )
    (root / "requirements.lock").write_text("# a lock\nstarlette==1.3.1\n    # via fastapi\nnumpy==2.4.4\n")
    (root / "mise.toml").write_text('[tools]\nuv = "0.11.18"\ncodex = "latest"\n')
    containers = root / "containers" / "tts"
    containers.mkdir(parents=True)
    # trailing dot + a real pin: the regex must capture 4.57.3, not "4.57.3."
    (containers / "Dockerfile").write_text('RUN pip install "transformers==4.57.3."  torch==2.11.0\n')


def test_enumerate_pins_covers_every_source(tmp_path: Path) -> None:
    _write(tmp_path)
    names = {p.name: p for p in deps.enumerate_pins(tmp_path)}
    # == pins from each source are picked up; the >= floor (httpx) is not a pin.
    assert "fastapi" in names and names["fastapi"].current == "0.136.1"
    assert "ruff" in names  # optional-dependencies
    assert "starlette" in names and names["starlette"].current == "1.3.1"  # lock
    assert "uv" in names and names["uv"].ecosystem == "mise"
    assert "codex" not in names  # "latest" is not a pin
    assert "httpx" not in names  # floor, not ==
    # Dockerfile pin: trailing dot stripped.
    assert names["transformers"].current == "4.57.3"
    assert names["torch"].current == "2.11.0"


def _pin(name: str = "pkg", current: str = "1.0.0") -> deps.Pin:
    return deps.Pin(name=name, current=current, ecosystem="pypi", source="pyproject.toml")


def test_classify_current_and_behind() -> None:
    assert deps._classify(_pin(current="1.0.0"), "1.0.0", None).status == "current"
    assert deps._classify(_pin(current="1.0.0"), "1.2.0", None).status == "behind"
    # unknown latest never fails the gate
    assert deps._classify(_pin(), None, None).status == "unknown"


def test_hold_suppresses_behind_until_a_newer_release_appears() -> None:
    hold = {"reason": "blocked", "reviewed_latest": "5.0.0"}
    # behind, but held at a reviewed latest of 5.0.0 -> held (acknowledged)
    assert deps._classify(_pin(current="4.0.0"), "5.0.0", hold).status == "held"
    # a release NEWER than reviewed_latest appears -> escalates, re-flagging it
    f = deps._classify(_pin(current="4.0.0"), "5.1.0", hold)
    assert f.status == "held_stale"
    assert f.reason == "blocked"


def test_gate_fails_on_behind_or_held_stale() -> None:
    ok = [deps.Finding("a", "1", "1", "current", "x"), deps.Finding("b", "1", "1", "held", "x")]
    assert not deps.gate_failed(ok)
    assert deps.gate_failed(ok + [deps.Finding("c", "1", "2", "behind", "x")])
    assert deps.gate_failed(ok + [deps.Finding("d", "1", "9", "held_stale", "x")])
