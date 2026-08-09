"""Hermetic tests for the dapo NetworkPolicy-relax watcher.

The native-edge-orchestrator chart applies ~100 NetworkPolicies in
dapo (incl. default-deny-all) that block its OWN bootstrap Jobs from
the k8s API on this Talos/CNI (10.96.0.1:443 i/o timeout) →
infra-status-config never advances → fusion-*/fido-* stick in
Init:CreateContainerConfigError. The chart re-applies the policies
through the long install, so the relax must be continuous.
"""

from __future__ import annotations

import sddc.cli  # noqa: F401  (resolves command registration, repo convention)
from sddc.commands.dapo import _dapo_netpol_relax_snippet


def test_clears_all_dapo_networkpolicies_only_when_present() -> None:
    s = _dapo_netpol_relax_snippet()
    assert "get networkpolicy -n dapo" in s
    assert "delete networkpolicy --all -n dapo --wait=false" in s
    # idempotent: only deletes when some exist (no churn once clear)
    assert '[ "${np:-0}" -gt 0 ]' in s


def test_recycles_only_errored_bootstrap_job_pods() -> None:
    s = _dapo_netpol_relax_snippet()
    assert '$3=="Error"||$3=="CrashLoopBackOff"' in s
    assert "grep -E 'create-|-job-'" in s
    assert 'delete pod "$j" -n dapo --ignore-not-found --wait=false' in s


def test_wall_clock_bounded_not_fixed_iteration() -> None:
    s = _dapo_netpol_relax_snippet()
    assert "seq 1 " not in s
    assert "end=$(( $(date +%s) + 14400 ))" in s
    assert "while [ $(date +%s) -lt $end ]" in s


def test_background_flag() -> None:
    assert _dapo_netpol_relax_snippet(background=True).rstrip().endswith("&")
    assert not _dapo_netpol_relax_snippet(background=False).rstrip().endswith("&")


def test_params_propagate() -> None:
    s = _dapo_netpol_relax_snippet(ns="neo", interval=9)
    assert "get networkpolicy -n neo" in s
    assert "delete networkpolicy --all -n neo" in s
    assert "sleep 9" in s
