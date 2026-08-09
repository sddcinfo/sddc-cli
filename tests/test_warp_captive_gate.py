"""WARP captive-portal gate unit tests.

Verifies that ``sddc gb10 warp up`` refuses to start when the default-
route uplink is in a captive-portal / limited / no-connectivity state.
The gate is the only thing preventing the failure mode where WARP
claims the default route + DNS=1.1.1.1 over an uplink wgcf cannot
tunnel through, leaving the appliance offline.

The tests stub :func:`sddc.commands.warp_gate._default_route_iface` and
:func:`sddc.commands.warp_gate._probe_upstream` so the suite never shells
out and runs deterministically without a network.
"""

from __future__ import annotations

import click
import pytest

from sddc.commands import warp_gate as gate_mod


def _stub(monkeypatch, *, iface: str | None, state: str, portal: str | None = None):
    """Pin both probe helpers to fixed return values for one test."""
    monkeypatch.setattr(gate_mod, "_default_route_iface", lambda: iface)
    monkeypatch.setattr(gate_mod, "_probe_upstream", lambda _i: (state, portal))


def test_gate_passes_when_full(monkeypatch):
    """connectivity=full → gate is a no-op, WARP would proceed."""
    _stub(monkeypatch, iface="enP7s7", state="full")
    # Returns None on pass; raises on refuse. Absence of raise IS the
    # assertion.
    gate_mod._assert_uplink_safe_for_warp()


@pytest.mark.parametrize(
    "state,portal",
    [
        ("portal", "https://hotel.example/login"),
        ("portal", None),
        ("limited", None),
        ("none", None),
    ],
)
def test_gate_refuses_non_full_states(monkeypatch, state, portal):
    """portal / limited / none → ClickException, never proceeds."""
    _stub(monkeypatch, iface="wlan_sta", state=state, portal=portal)
    with pytest.raises(click.ClickException) as exc_info:
        gate_mod._assert_uplink_safe_for_warp()
    msg = exc_info.value.message
    assert state in msg, f"refusal message should name the state ({state!r}): {msg}"
    assert "wlan_sta" in msg, "refusal message should name the iface"
    if portal:
        assert portal in msg, "refusal message should include the portal URL when known"


def test_gate_refuses_when_no_default_route(monkeypatch):
    """No default route at all → refuse with the bring-up-uplink hint."""
    _stub(monkeypatch, iface=None, state="none")
    with pytest.raises(click.ClickException) as exc_info:
        gate_mod._assert_uplink_safe_for_warp()
    assert "default route" in exc_info.value.message


def test_default_route_parser_prefers_lowest_metric(monkeypatch):
    """Realistic /sbin/ip output: 3 default routes, the metric-50 one wins."""
    fake_stdout = (
        "default via 192.168.8.1 dev enP7s7 proto dhcp src 192.168.8.10 metric 100\n"
        "default via 172.20.0.1 dev wlan_sta proto dhcp src 172.20.6.17 metric 50\n"
        "default via 10.0.0.1 dev eth1 proto static metric 600\n"
    )

    class _FakeProc:
        stdout = fake_stdout
        returncode = 0

    monkeypatch.setattr(gate_mod.subprocess, "run", lambda *_a, **_k: _FakeProc())
    assert gate_mod._default_route_iface() == "wlan_sta"


def test_default_route_parser_no_routes(monkeypatch):
    class _FakeProc:
        stdout = ""
        returncode = 0

    monkeypatch.setattr(gate_mod.subprocess, "run", lambda *_a, **_k: _FakeProc())
    assert gate_mod._default_route_iface() is None


def test_default_route_parser_handles_metricless_default(monkeypatch):
    """A default line with no `metric` keyword used to crash via IndexError."""
    fake_stdout = "default via 10.0.0.1 dev wlan0 proto static\n"

    class _FakeProc:
        stdout = fake_stdout
        returncode = 0

    monkeypatch.setattr(gate_mod.subprocess, "run", lambda *_a, **_k: _FakeProc())
    assert gate_mod._default_route_iface() == "wlan0"
