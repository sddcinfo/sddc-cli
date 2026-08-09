"""Pure coherence-verdict logic for the GB10 mode/port contract.

These run with no hardware: ``evaluate`` is pure, so we feed it literal signal
sets and assert the verdict. The key case is the half-state that started all
this (splatfarm owns the radio but a meeting-scribe unit is still active), which
must read as INCOHERENT with an actionable fix.
"""

from __future__ import annotations

from sddc.commands.gb10_coherence import Signals, evaluate


def _splat(**over) -> Signals:
    base = dict(
        radio_claimed=True,
        admin_surface="gb10-admin",
        ms_main_active=False,
        ms_net_active=False,
        splat_captive_active=True,
        splat_ap_active=True,
    )
    base.update(over)
    return Signals(**base)


def _scribe(**over) -> Signals:
    base = dict(
        radio_claimed=False,
        admin_surface="gb10-admin",
        ms_main_active=True,
        ms_net_active=True,
        splat_captive_active=False,
        splat_ap_active=False,
    )
    base.update(over)
    return Signals(**base)


def test_splat_mode_coherent() -> None:
    v = evaluate(_splat())
    assert v["mode"] == "splat"
    assert v["coherent"] is True
    assert v["issues"] == []


def test_scribe_mode_coherent() -> None:
    v = evaluate(_scribe())
    assert v["mode"] == "meeting-scribe"
    assert v["coherent"] is True


def test_halfstate_scribe_main_active_in_splat_is_incoherent() -> None:
    """The original incident: splatfarm owns the radio but meeting-scribe.service
    is still up fighting for :443."""
    v = evaluate(_splat(ms_main_active=True))
    assert v["coherent"] is False
    keys = {i.key for i in v["issues"]}
    assert "scribe-main-in-splat" in keys
    assert all(i.fix for i in v["issues"]), "every issue must carry a fix command"


def test_halfstate_scribe_net_active_in_splat_is_incoherent() -> None:
    v = evaluate(_splat(ms_net_active=True))
    assert {i.key for i in v["issues"]} == {"scribe-net-in-splat"}


def test_splat_ap_up_without_captive_is_incoherent() -> None:
    v = evaluate(_splat(splat_captive_active=False))
    assert {i.key for i in v["issues"]} == {"splat-captive-missing"}


def test_splat_running_outside_splat_is_incoherent() -> None:
    """Radio not claimed but splatfarm AP/captive still running: the leftover
    half-state that squats :80 and blocks meeting-scribe's net daemon."""
    v = evaluate(_scribe(splat_ap_active=True))
    assert {i.key for i in v["issues"]} == {"splat-running-outside-splat"}


def test_admin_4443_down_is_incoherent_in_any_mode() -> None:
    """:4443 must answer in every mode; a missing surface is always an issue."""
    for sig in (_splat(admin_surface=None), _scribe(admin_surface="net-daemon-admin")):
        v = evaluate(sig)
        assert "admin-4443-down" in {i.key for i in v["issues"]}


def test_dev_overlay_active_warns_without_flipping_coherent() -> None:
    """A `sddc gb10 dev` overlay is intentional, so it surfaces as an advisory
    WARNING and must NOT make doctor exit non-zero (coherent stays True)."""
    v = evaluate(_scribe(dev_overlay="stacks: meetingscribe, deployed 2026-06-30T07:12Z"))
    assert v["coherent"] is True
    assert [w.key for w in v["warnings"]] == ["dev-overlay-active"]
    assert "/data/repos-dev" in v["warnings"][0].detail
    assert "sddc gb10 dev restore" in v["warnings"][0].fix


def test_no_dev_overlay_no_warnings() -> None:
    assert evaluate(_scribe())["warnings"] == []
    assert evaluate(_splat())["warnings"] == []


def test_dev_overlay_summary_reads_marker(monkeypatch, tmp_path) -> None:
    from sddc.commands import gb10_coherence as coh

    marker = tmp_path / ".active.json"
    marker.write_text('{"deployed_at": "2026-06-30T07:12Z", "stacks": ["meetingscribe"]}\n')
    monkeypatch.setattr(coh, "DEV_OVERLAY_MARKER", str(marker))
    summary = coh._dev_overlay_summary()
    assert summary is not None
    assert "meetingscribe" in summary
    assert "2026-06-30T07:12Z" in summary


def test_dev_overlay_summary_none_when_absent(monkeypatch, tmp_path) -> None:
    from sddc.commands import gb10_coherence as coh

    monkeypatch.setattr(coh, "DEV_OVERLAY_MARKER", str(tmp_path / "nope.json"))
    assert coh._dev_overlay_summary() is None
