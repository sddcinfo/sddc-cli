"""Hermetic tests for the post-install reconciliation helpers.

Locks the fixes from the long 2026-05-17/18 debugging session against
regression - the dell.com-redirect cause (Keycloak issuer), the dapo
webhook TLS chain bug, the NATS accounts reload race, the realm
attributes, and the namespace label gate.
"""

from __future__ import annotations

from unittest.mock import patch

import sddc.cli  # noqa: F401
import sddc.tools.kubectl as kmod
from sddc.commands.dapo import (
    _configure_org_realm,
    _ensure_keycloak_hostname_pinned,
    _label_dap_namespace_for_webhook_inject,
    _restart_dapo_nats,
)


def _kube(scripted):
    calls = []

    def fake(args, timeout=None, kubeconfig=None):
        calls.append(list(args))
        return scripted(list(args))

    return calls, fake


def test_keycloak_hostname_pinning_sets_env_and_scales_to_one() -> None:
    def script(args):
        if "get" in args and "statefulset" in args and "-o" in args:
            return (True, "statefulset.apps/dsp-iam-login-svc\n", "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _ensure_keycloak_hostname_pinned("/tmp/kc")

    flat = [" ".join(c) for c in calls]
    # KC_HOSTNAME env set on the keycloak container of the STS
    assert any("set env statefulset/dsp-iam-login-svc -c keycloak" in f for f in flat)
    assert any("KC_HOSTNAME=https://dap-portal.sddc.info/auth" in f for f in flat)
    assert any("KC_HOSTNAME_BACKCHANNEL_DYNAMIC=false" in f for f in flat)
    # Scaled to single replica
    assert any("scale statefulset dsp-iam-login-svc --replicas=1" in f for f in flat)
    assert "KC_HOSTNAME" in status and "replicas=1" in status


def test_keycloak_hostname_pinning_skips_when_sts_absent() -> None:
    calls, fake = _kube(lambda a: (False, "", "NotFound"))
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _ensure_keycloak_hostname_pinned("/tmp/kc")
    assert "skip" in status
    # No mutations performed
    assert not any("set env" in " ".join(c) or "scale" in " ".join(c) for c in calls)


def test_label_dap_namespace_for_webhook_inject_covers_both_ns() -> None:
    calls, fake = _kube(lambda a: (True, "", ""))
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        labeled = _label_dap_namespace_for_webhook_inject("/tmp/kc")
    assert labeled == ["dapp", "dapo"]
    flat = [" ".join(c) for c in calls]
    # Required label key/value
    assert any("label ns dapp hzp.iam.webhook/active=true --overwrite" in f for f in flat)
    assert any("label ns dapo hzp.iam.webhook/active=true --overwrite" in f for f in flat)


def test_restart_dapo_nats_does_rollout_restart() -> None:
    calls, fake = _kube(lambda a: (True, "", ""))
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        assert _restart_dapo_nats("/tmp/kc") is True
    assert any(c[:6] == ["-n", "dapo", "rollout", "restart", "statefulset", "nats-jetstream"] for c in calls)


def test_configure_org_realm_sets_frontend_url_and_disables_bfp() -> None:
    import base64

    pw = base64.b64encode(b"masterpw").decode()

    def script(args):
        if "get" in args and "secret" in args and "keycloak-secret" in args:
            return (True, pw, "")
        if "exec" in args:
            # Capture the kcadm script for assertions; report success.
            return (True, "OK\n", "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        ok = _configure_org_realm("/tmp/kc", "REALM-ABC")
    assert ok is True
    exec_calls = [c for c in calls if "exec" in c]
    assert exec_calls, "kcadm exec call should be issued"
    payload = " ".join(exec_calls[0])
    # Targets the right pod + uses kcadm
    assert "dsp-iam-login-svc-0" in payload
    assert "-c keycloak" in payload
    assert "/opt/keycloak/bin/kcadm.sh" in payload
    # Pushes the two attribute updates we need
    assert "update realms/REALM-ABC" in payload
    assert "attributes.frontendUrl" in payload
    assert "https://dap-portal.sddc.info/auth" in payload
    assert "bruteForceProtected=false" in payload


def test_configure_org_realm_returns_false_when_secret_missing() -> None:
    def script(args):
        if "get" in args and "secret" in args:
            return (False, "", "NotFound")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        ok = _configure_org_realm("/tmp/kc", "REALM-ABC")
    assert ok is False
    assert not any("exec" in c for c in calls)
