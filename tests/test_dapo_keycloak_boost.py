"""Hermetic tests for the Keycloak CPU-boost snippet.

Pins the regression that hung every clean install at the portal phase:
DAP's vendor chart caps Keycloak (dsp-iam-login-svc) at 500m CPU; an
un-`--optimized` Keycloak then takes ~350s to boot (Quarkus build +
realm import), exceeding the pod's 315s startupProbe budget, so kubelet
SIGTERMs it the instant it becomes ready → infinite restart-loop → never
Ready → `helm --install --wait dap-portal` times out and the whole
install fails. The snippet raises the limit to a proven-good 4 CPU the
moment the StatefulSet appears, before the pods get stuck.
"""

from __future__ import annotations

import sddc.cli  # noqa: F401  (resolves command registration, repo convention)
from sddc.commands.dapo import _keycloak_boost_snippet


def test_default_targets_dsp_iam_login_svc_at_4cpu() -> None:
    s = _keycloak_boost_snippet()
    assert "dsp-iam-login-svc" in s
    assert "-n dapp get statefulset dsp-iam-login-svc" in s
    assert "kubectl -n dapp patch statefulset dsp-iam-login-svc --type=json" in s
    assert '"value":"4"' in s  # limits.cpu
    assert '"value":"1"' in s  # requests.cpu
    assert "/spec/template/spec/containers/0/resources/limits/cpu" in s


def test_relaxes_startupprobe_failure_threshold() -> None:
    """The deterministic fix: CPU alone is insufficient (Keycloak's
    ~330s cold boot under load still exceeds the 315s probe budget), so
    the snippet MUST also raise startupProbe.failureThreshold."""
    s = _keycloak_boost_snippet()
    assert "/spec/template/spec/containers/0/startupProbe/failureThreshold" in s
    assert '"value":180}' in s  # JSON number, not quoted
    assert "startupProbe.failureThreshold" in s  # it reads the live value too


def test_recycles_pods_after_corrective_patch() -> None:
    """A StatefulSet patch never reaches a crash-looping pod (it restarts
    its container in-place with the old spec). The snippet MUST also
    delete <sts>-0/-1 after patching so they're recreated with the
    relaxed probe - but only in the patch branch (idempotent)."""
    s = _keycloak_boost_snippet()
    assert "delete pod dsp-iam-login-svc-0 dsp-iam-login-svc-1 --ignore-not-found" in s
    # the delete is chained to a SUCCESSFUL patch (only when off-target)
    assert "--type=json -p '" in s and "&& { kubectl -n dapp delete pod" in s
    assert "--wait=false" in s


def test_idempotent_only_patches_when_below_target() -> None:
    """Patch ONLY when CPU *or* failureThreshold is off target - a
    same-value RollingUpdate patch would be pointless churn."""
    s = _keycloak_boost_snippet()
    assert 'jsonpath="{.spec.template.spec.containers[0].resources.limits.cpu}"' in s
    assert '[ "$cur" != "4" ] || [ "$ft" != "180" ]' in s
    assert '[ -n "$cur" ]' in s  # only act once the STS actually exists


def test_wall_clock_bounded_not_fixed_iteration() -> None:
    """Polls on a real clock for the whole install window (the STS
    appears well into install-upgrade.sh), not a fixed seq budget."""
    s = _keycloak_boost_snippet()
    assert "seq 1 " not in s
    assert "end=$(( $(date +%s) + 14400 ))" in s
    assert "while [ $(date +%s) -lt $end ]" in s


def test_background_flag() -> None:
    assert _keycloak_boost_snippet(background=True).rstrip().endswith("&")
    assert not _keycloak_boost_snippet(background=False).rstrip().endswith("&")


def test_params_propagate() -> None:
    s = _keycloak_boost_snippet(cpu="6", cpu_req="2", failure_threshold=240, ns="dapp2", sts="kc-sts", interval=9)
    assert "-n dapp2 get statefulset kc-sts" in s
    assert '"value":"6"' in s
    assert '"value":"2"' in s
    assert '"value":240}' in s
    assert '[ "$cur" != "6" ] || [ "$ft" != "240" ]' in s
    assert "sleep 9" in s
