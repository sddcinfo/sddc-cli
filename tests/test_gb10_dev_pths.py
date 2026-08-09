"""Multi-entry-point .pth handling in `sddc gb10 dev`.

Regression for the 2026-07-10 split brain: sddc-cli has TWO editable entry
points (the mise python behind /usr/local/bin/sddc and the /data/repos deploy
venv behind ~/.local/bin/sddc, which wins PATH in login shells). deploy only
repointed the first .pth found, so the gpu-boot unit and console jobs kept
running stale public main while `dev status` reported DEV overlay.
"""

from __future__ import annotations

from pathlib import Path

from sddc.commands import gb10_dev as gd


def test_sddc_cli_component_searches_both_entry_points() -> None:
    comp = gd._BY_KEY["sddc-cli"]
    assert "/data/repos/sddc-cli/.venv" in comp.pth_search
    assert any("mise" in base for base in comp.pth_search)


def test_resolve_pths_collects_all_bases(monkeypatch) -> None:
    comp = gd._BY_KEY["sddc-cli"]
    by_base = {
        comp.pth_search[0]: "/mise/site-packages/_editable_impl_sddc_cli.pth",
        comp.pth_search[1]: "/data/repos/sddc-cli/.venv/sp/_editable_impl_sddc_cli.pth",
    }

    class R:
        def __init__(self, stdout: str) -> None:
            self.stdout = stdout
            self.returncode = 0

    monkeypatch.setattr(gd, "_sh", lambda argv, **k: R(by_base.get(argv[3], "") + "\n"))
    pths = gd._resolve_pths(comp)
    assert [str(p) for p in pths] == list(by_base.values())


def test_status_reports_mixed_when_entry_points_disagree(monkeypatch, capsys) -> None:
    pths = [Path("/a/one.pth"), Path("/b/two.pth")]
    contents = {
        Path("/a/one.pth"): "/data/repos-dev/sddc-cli/src",
        Path("/b/two.pth"): "/data/repos/sddc-cli/src",
    }
    monkeypatch.setattr(gd, "_resolve_pths", lambda c: pths if c.key == "sddc-cli" else [])
    monkeypatch.setattr(gd, "_read_pth", lambda p: contents[p])
    monkeypatch.setattr(gd, "_read_marker", dict)
    from click.testing import CliRunner

    from sddc.cli import cli

    result = CliRunner().invoke(cli, ["gb10", "dev", "status"])
    assert result.exit_code == 0, result.output
    assert "MIXED (!)" in result.output


def test_restore_repoints_every_overlay_pth(monkeypatch) -> None:
    pths = [Path("/a/one.pth"), Path("/b/two.pth")]
    contents = {
        Path("/a/one.pth"): "/data/repos-dev/sddc-cli/src",
        Path("/b/two.pth"): "/data/repos-dev/sddc-cli/src",
    }
    written: dict[Path, str] = {}
    monkeypatch.setattr(gd, "_resolve_pths", lambda c: pths if c.key == "sddc-cli" else [])
    monkeypatch.setattr(gd, "_read_pth", lambda p: written.get(p, contents[p]))
    monkeypatch.setattr(gd, "_write_pth", lambda p, content: written.__setitem__(p, content))
    monkeypatch.setattr(gd, "_restart_services", lambda units: None)
    monkeypatch.setattr(gd, "_delete_marker", lambda: None)
    from click.testing import CliRunner

    from sddc.cli import cli

    result = CliRunner().invoke(cli, ["gb10", "dev", "restore", "--host-only"])
    assert result.exit_code == 0, result.output
    assert set(written) == set(pths)
    for content in written.values():
        assert "/data/repos-dev/" not in content
