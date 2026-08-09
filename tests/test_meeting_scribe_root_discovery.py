"""Tests for k3s repo-root discovery (A9c).

The freshly-onboarded GB10 clones meetingscribe to ~/meetingscribe while the
sddc CLI runs from /opt/sddc-cli - the helper MUST resolve ~/<repo> first.
"""

from __future__ import annotations

from pathlib import Path

import sddc.cli  # noqa: F401
from sddc.commands.k3s import _core


def test_meeting_scribe_root_prefers_home_clone(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    # /data/repos exists on a GB10 appliance; point the candidate elsewhere so
    # the home-clone path is exercised in isolation.
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path / "no-appliance"))
    repo = tmp_path / "meetingscribe"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='meeting-scribe'\n")
    assert _core._meeting_scribe_root() == repo


def test_meeting_scribe_root_prefers_appliance_data_repos(tmp_path, monkeypatch):
    # The GB10 bootstrap clones into /data/repos/<n>; that layout outranks the
    # ~/<repo> onboard clone and the monorepo checkout.
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path / "data" / "repos"))
    repo = tmp_path / "data" / "repos" / "meetingscribe"
    repo.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='meetingscribe'\n")
    assert _core._meeting_scribe_root() == repo


def test_autosre_root_prefers_appliance_data_repos(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path / "data" / "repos"))
    repo = tmp_path / "data" / "repos" / "autosre"
    (repo / "helm" / "autosre").mkdir(parents=True)
    assert _core._autosre_root() == repo


def test_meeting_scribe_root_falls_through_to_monorepo(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path / "no-appliance"))
    repo = tmp_path / "sddcinfo" / "repos" / "meetingscribe"
    repo.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='meeting-scribe'\n")
    assert _core._meeting_scribe_root() == repo


def test_autosre_root_prefers_home_clone(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path / "no-appliance"))
    repo = tmp_path / "autosre"
    (repo / "helm" / "autosre").mkdir(parents=True)
    assert _core._autosre_root() == repo
