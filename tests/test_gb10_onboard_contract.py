"""Tests for gb10_onboard heartbeat + target-python contract (A9d, A10).

Hermetic: mocks urllib + filesystem; no network, no real onboarding.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import sddc.cli  # noqa: F401
from sddc.commands import gb10_onboard
from sddc.commands.gb10_onboard import OnboardStage
from sddc.output import SddcError

# The exact stage set the provision-api validates against. If onboard's enum
# drifts from this, the cross-repo /heartbeat contract breaks (provision-api
# returns 400). This list is duplicated here intentionally as the canonical
# contract assertion.
_EXPECTED_STAGES = {
    "target_python_resolved",
    "system_deps",
    "k3s_install",
    "clone_meeting_scribe",
    "clone_autosre",
    "configure_system",
    "ap_survivability",
    "venv_setup",
    "import_images",
    "helm_deploy",
    "autosre_k3s_enable",
    "meeting_scribe_k3s_enable",
    "validate",
    "complete",
}


def test_onboard_stage_enum_matches_provision_api_contract():
    assert {s.value for s in OnboardStage} == _EXPECTED_STAGES


def test_emit_heartbeat_noop_without_server(monkeypatch):
    monkeypatch.delenv("SDDC_PROVISIONING_SERVER", raising=False)
    calls = []
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: calls.append(a))
    gb10_onboard._emit_heartbeat(OnboardStage.SYSTEM_DEPS, phase="ok")
    assert calls == []  # no server → no POST


def test_emit_heartbeat_posts_when_server_set(monkeypatch):
    monkeypatch.setenv("SDDC_PROVISIONING_SERVER", "http://10.88.0.1")
    monkeypatch.setattr(gb10_onboard, "_read_primary_mac", lambda: "aa:bb:cc:dd:ee:ff")

    posted = {}

    class _Resp:
        def read(self):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=5):
        import json

        posted["url"] = req.full_url
        posted["body"] = json.loads(req.data)
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    gb10_onboard._emit_heartbeat(OnboardStage.VENV_SETUP, phase="fail", detail="boom")
    assert posted["url"] == "http://10.88.0.1/heartbeat"
    assert posted["body"] == {
        "mac": "aa:bb:cc:dd:ee:ff",
        "stage": "venv_setup",
        "phase": "fail",
        "detail": "boom",
    }


def test_emit_heartbeat_swallows_errors(monkeypatch):
    monkeypatch.setenv("SDDC_PROVISIONING_SERVER", "http://10.88.0.1")

    def boom(*a, **k):
        raise OSError("network down")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    # Must NOT raise - onboarding continues even if the server is gone.
    gb10_onboard._emit_heartbeat(OnboardStage.COMPLETE)


def test_fetch_target_python_from_manifest():
    assert gb10_onboard._fetch_target_python({"target_python": "3.12"}) == "3.12"


def test_fetch_target_python_missing_raises():
    with pytest.raises(SddcError, match="target_python"):
        gb10_onboard._fetch_target_python({})


def test_no_python314_literal_in_onboard():
    # A9d: every python version must come from the manifest, never hardcoded.
    src = Path(gb10_onboard.__file__).read_text()
    assert "python3.14" not in src
    assert "3.14" not in src


def test_check_system_deps_uses_target_python(monkeypatch):
    # nvidia-smi present, disk OK, but python3.12 absent → must fail naming it.
    def fake_which(name):
        if name == "nvidia-smi":
            return "/usr/bin/nvidia-smi"
        return None  # no python at all

    monkeypatch.setattr(gb10_onboard.shutil, "which", fake_which)
    monkeypatch.setattr(
        gb10_onboard.subprocess,
        "run",
        lambda *a, **k: __import__("subprocess").CompletedProcess(a, 0, "", ""),
    )
    monkeypatch.setattr(gb10_onboard.os, "statvfs", lambda p: type("S", (), {"f_bavail": 10**9, "f_frsize": 4096})())
    # _resolve_python also probes hardcoded fallbacks (/usr/local/bin/python3.12,
    # mise install paths) via Path.exists, which fake_which does NOT cover. On a
    # host that actually has one of those (e.g. a Homebrew Mac with python3.12 in
    # /usr/local/bin) the interpreter resolves and the expected failure never
    # fires. Force every candidate path absent so "no python" is truly simulated.
    monkeypatch.setattr(Path, "exists", lambda self: False)
    with pytest.raises(SddcError):
        gb10_onboard._check_system_deps("3.12")
