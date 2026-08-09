"""Hermetic tests for the 8 DAP 2.0.0.1 chart-bug workarounds.

Locks the runtime fixes from the 2026-05-18 install postmortem against
regression. Each helper is idempotent - pass twice, second call should
short-circuit; the tests assert both that the patch IS issued the first
time AND that it is NOT re-issued when the cluster already shows the
patched state.
"""

from __future__ import annotations

import base64
import json
from unittest.mock import patch

import sddc.cli  # noqa: F401
import sddc.tools.kubectl as kmod
from sddc.commands.dapo._chart_fixes import (
    _ensure_dapo_eula_accepted,
    _ensure_dapo_orchestrator_ingress_class,
    _ensure_dapp_edgevault_service_unsealed_only,
    _ensure_dapp_vault_bootstrap_single_pod,
    _ensure_dsp_iam_login_single_replica,
    _force_complete_opensearch_manage_job,
    _override_dapp_edgevault_vault_readiness,
    _reissue_dapo_imtls_certs,
    _restart_dapp_pgpool_for_service_users,
)


def _kube(scripted):
    """Return (call_log, fake_kubectl_cmd) with `scripted(args) -> (ok, out, err)`."""
    calls = []

    def fake(args, timeout=None, kubeconfig=None, stdin=None):
        calls.append(list(args))
        return scripted(list(args))

    return calls, fake


# ---------------------------------------------------------------------------
# _ensure_dapp_vault_bootstrap_single_pod
# ---------------------------------------------------------------------------


def test_vault_bootstrap_single_pod_patches_when_three() -> None:
    job_doc = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": "vault-bootstrap", "namespace": "dapp"},
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "vault-bootstrap-container",
                            "env": [
                                {"name": "VAULT_POD_NAMES", "value": "edgevault-0,edgevault-1,edgevault-2"},
                                {"name": "VAULT_HOST", "value": "http://edgevault.dapp.svc.cluster.local"},
                            ],
                        }
                    ]
                }
            }
        },
    }

    def script(args):
        if "jsonpath" in " ".join(args) and "VAULT_POD_NAMES" in " ".join(args):
            return (True, "edgevault-0,edgevault-1,edgevault-2", "")
        if "-o" in args and "json" in args:
            return (True, json.dumps(job_doc), "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _ensure_dapp_vault_bootstrap_single_pod("/tmp/kc")

    assert "patched" in status
    flat = [" ".join(c) for c in calls]
    assert any("delete job vault-bootstrap" in f for f in flat)
    assert any(c[:1] == ["apply"] for c in calls)


def test_vault_bootstrap_single_pod_is_idempotent() -> None:
    def script(args):
        if "jsonpath" in " ".join(args):
            return (True, "edgevault-2", "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _ensure_dapp_vault_bootstrap_single_pod("/tmp/kc")
    assert "already patched" in status
    assert not any("delete" in " ".join(c) for c in calls)


def test_vault_bootstrap_single_pod_skip_when_absent() -> None:
    calls, fake = _kube(lambda a: (False, "", "NotFound"))
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _ensure_dapp_vault_bootstrap_single_pod("/tmp/kc")
    assert "skip" in status


# ---------------------------------------------------------------------------
# _ensure_dapp_edgevault_service_unsealed_only
# ---------------------------------------------------------------------------


def test_edgevault_service_selector_patches_when_absent_label() -> None:
    def script(args):
        if "get" in args and "svc" in args:
            return (True, "", "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _ensure_dapp_edgevault_service_unsealed_only("/tmp/kc")
    assert "vault-sealed=false" in status
    flat = [" ".join(c) for c in calls]
    assert any("patch svc edgevault" in f and "vault-sealed" in f for f in flat)


def test_edgevault_service_selector_idempotent() -> None:
    calls, fake = _kube(lambda a: (True, "false", "") if "get" in a else (True, "", ""))
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _ensure_dapp_edgevault_service_unsealed_only("/tmp/kc")
    assert "already" in status
    assert not any("patch" in c for c in calls)


# ---------------------------------------------------------------------------
# _override_dapp_edgevault_vault_readiness
# ---------------------------------------------------------------------------


def test_edgevault_readiness_patches_when_vault_status_probe() -> None:
    def script(args):
        joined = " ".join(args)
        if "readinessProbe.exec.command" in joined:
            return (True, '["vault","status","-tls-skip-verify"]', "")
        if "containers[*]" in joined:
            return (True, "unseal-container vault hzp-iam-proxy", "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _override_dapp_edgevault_vault_readiness("/tmp/kc")
    assert "always-succeed" in status
    flat = [" ".join(c) for c in calls]
    patch_call = next(c for c in calls if "patch" in c and "sts" in c and "edgevault" in c)
    body = patch_call[-1]
    # vault is the 2nd container (index=1)
    assert '"path": "/spec/template/spec/containers/1/readinessProbe"' in body


def test_edgevault_readiness_idempotent_when_already_patched() -> None:
    calls, fake = _kube(
        lambda a: (True, '["/bin/sh","-ec","true"]', "") if "readinessProbe" in " ".join(a) else (True, "", "")
    )
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _override_dapp_edgevault_vault_readiness("/tmp/kc")
    assert "already" in status
    assert not any("patch" in c for c in calls)


# ---------------------------------------------------------------------------
# _ensure_dsp_iam_login_single_replica
# ---------------------------------------------------------------------------


def test_keycloak_scale_to_1_when_3() -> None:
    def script(args):
        if "jsonpath={.spec.replicas}" in " ".join(args):
            return (True, "3", "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _ensure_dsp_iam_login_single_replica("/tmp/kc")
    assert "scaled to 1" in status
    flat = [" ".join(c) for c in calls]
    assert any("scale sts dsp-iam-login-svc --replicas=1" in f for f in flat)
    # Also flushes downstream consumers
    for pod_label in ("dsp-iam-session-svc", "dsp-iam-token-svc", "dsp-portal-infra-svc"):
        assert any(f"delete pod -l app={pod_label}" in f for f in flat)


def test_keycloak_scale_to_1_idempotent() -> None:
    calls, fake = _kube(lambda a: (True, "1", "") if "jsonpath" in " ".join(a) else (True, "", ""))
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _ensure_dsp_iam_login_single_replica("/tmp/kc")
    assert "already at 1" in status
    assert not any("scale" in c for c in calls)


# ---------------------------------------------------------------------------
# _restart_dapp_pgpool_for_service_users
# ---------------------------------------------------------------------------


def test_pgpool_restart_when_bootstrap_complete_and_not_yet_restarted() -> None:
    def script(args):
        joined = " ".join(args)
        if "postgresql-credentials-bootstrap" in joined and "status.succeeded" in joined:
            return (True, "1", "")
        if "annotations.sddc-pgpool-bootstrap-restart" in joined:
            return (True, "", "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _restart_dapp_pgpool_for_service_users("/tmp/kc")
    assert "rolled" in status
    flat = [" ".join(c) for c in calls]
    assert any("rollout restart deploy postgres" in f for f in flat)
    assert any("annotate deploy postgres sddc-pgpool-bootstrap-restart=done" in f for f in flat)


def test_pgpool_restart_idempotent_when_already_annotated() -> None:
    def script(args):
        joined = " ".join(args)
        if "postgresql-credentials-bootstrap" in joined and "status.succeeded" in joined:
            return (True, "1", "")
        if "annotations.sddc-pgpool-bootstrap-restart" in joined:
            return (True, "done", "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _restart_dapp_pgpool_for_service_users("/tmp/kc")
    assert "already restarted" in status
    assert not any("rollout" in c for c in calls)


def test_pgpool_restart_skip_when_bootstrap_not_complete() -> None:
    def script(args):
        if "status.succeeded" in " ".join(args):
            return (True, "0", "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _restart_dapp_pgpool_for_service_users("/tmp/kc")
    assert "skip" in status
    assert not any("rollout" in c for c in calls)


# ---------------------------------------------------------------------------
# _force_complete_opensearch_manage_job
# ---------------------------------------------------------------------------


def test_opensearch_manage_force_complete_when_not_yet_succeeded() -> None:
    def script(args):
        if "status.succeeded" in " ".join(args):
            return (True, "0", "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _force_complete_opensearch_manage_job("/tmp/kc", "dapp", "dsp-portal-opensearch-manage")
    assert "force-Complete" in status
    patch_calls = [c for c in calls if "patch" in c and "subresource=status" in " ".join(c)]
    assert len(patch_calls) == 1
    body = patch_calls[0][-1]
    assert '"type": "Complete"' in body
    assert '"status": "True"' in body
    assert '"type": "SuccessCriteriaMet"' in body


def test_opensearch_manage_force_complete_idempotent() -> None:
    calls, fake = _kube(lambda a: (True, "1", "") if "status.succeeded" in " ".join(a) else (True, "", ""))
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _force_complete_opensearch_manage_job("/tmp/kc", "dapp", "dsp-portal-opensearch-manage")
    assert "already Complete" in status
    assert not any("patch" in c for c in calls)


# ---------------------------------------------------------------------------
# _ensure_dapo_orchestrator_ingress_class
# ---------------------------------------------------------------------------


def test_orchestrator_ingress_class_patches_haproxy_to_nginx() -> None:
    def script(args):
        if "ingressClassName" in " ".join(args):
            return (True, "haproxy", "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _ensure_dapo_orchestrator_ingress_class("/tmp/kc")
    assert "nginx" in status
    flat = [" ".join(c) for c in calls]
    assert any("patch ingress nginx-gw" in f and "ingressClassName" in f for f in flat)


def test_orchestrator_ingress_class_idempotent_when_already_nginx() -> None:
    calls, fake = _kube(lambda a: (True, "nginx", "") if "ingressClassName" in " ".join(a) else (True, "", ""))
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _ensure_dapo_orchestrator_ingress_class("/tmp/kc")
    assert "already" in status
    assert not any("patch" in c for c in calls)


# ---------------------------------------------------------------------------
# _reissue_dapo_imtls_certs
# ---------------------------------------------------------------------------


def test_reissue_imtls_certs_skip_when_vault_secret_absent() -> None:
    def script(args):
        if "vault-secret" in " ".join(args):
            return (True, "", "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _reissue_dapo_imtls_certs("/tmp/kc")
    assert "skip" in status
    assert not any("exec" in c for c in calls)


def test_reissue_imtls_certs_processes_each_unannotated_secret() -> None:
    issued_payload = {
        "data": {
            "certificate": "-----CERT-----",
            "private_key": "-----KEY-----",
            "issuing_ca": "-----CA-----",
        }
    }

    state = {"annotated": set()}

    def script(args):
        joined = " ".join(args)
        if "secret vault-secret" in joined and "ROOT_TOKEN" in joined:
            return (True, base64.b64encode(b"hvs.faketoken").decode(), "")
        if "get svc" in joined and "items" in joined:
            return (True, "edgevault postgres pgpool ", "")
        if "secrets" in args and "items[?(@.data.server\\.crt)]" in joined:
            return (
                True,
                "postgresql-imtls-secret hzp-scheduler-svc-imtls-secret keycloak-imtls-secret ",
                "",
            )
        if "annotations.sddc-reissued" in joined:
            return (True, "", "")
        if "exec edgevault-2" in joined:
            return (True, json.dumps(issued_payload), "")
        if "patch secret" in joined:
            return (True, "", "")
        if "annotate secret" in joined and "sddc-reissued=true" in joined:
            return (True, "", "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _reissue_dapo_imtls_certs("/tmp/kc")
    assert "reissued=3" in status
    flat = [" ".join(c) for c in calls]
    assert sum(1 for f in flat if "exec edgevault-2" in f and "pki/eo/issue" in f) == 3
    assert sum(1 for f in flat if "annotate secret" in f and "sddc-reissued=true" in f) == 3


# ---------------------------------------------------------------------------
# _ensure_dapo_eula_accepted
# ---------------------------------------------------------------------------


def test_eula_accepted_inserts_when_table_empty() -> None:
    """First-time install: eula table empty → row inserted via psql."""

    def script(args):
        joined = " ".join(args)
        if "secret postgres-secret" in joined and "postgres-password" in joined:
            return (True, base64.b64encode(b"pgpw").decode(), "")
        if "SELECT COUNT" in joined and "FROM eula" in joined:
            return (True, "0", "")
        if "INSERT INTO eula" in joined:
            return (True, "INSERT 0 1", "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _ensure_dapo_eula_accepted("/tmp/kc")
    assert "inserted eula row id=" in status
    flat = [" ".join(c) for c in calls]
    assert any("INSERT INTO eula" in f for f in flat)
    assert any("v1.0" in f for f in flat)


def test_eula_accepted_idempotent_when_active_row_present() -> None:
    """Re-run on already-accepted install: no INSERT issued."""

    def script(args):
        joined = " ".join(args)
        if "secret postgres-secret" in joined and "postgres-password" in joined:
            return (True, base64.b64encode(b"pgpw").decode(), "")
        if "SELECT COUNT" in joined and "FROM eula" in joined:
            return (True, "1", "")
        return (True, "", "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _ensure_dapo_eula_accepted("/tmp/kc")
    assert status == "already accepted"
    assert not any("INSERT" in " ".join(c) for c in calls)


def test_eula_accepted_skips_when_postgres_secret_absent() -> None:
    """Missing postgres-secret short-circuits with a skip status."""
    calls, fake = _kube(lambda a: (False, "", "NotFound") if "postgres-secret" in " ".join(a) else (True, "", ""))
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _ensure_dapo_eula_accepted("/tmp/kc")
    assert "skip" in status
    assert "postgres-secret absent" in status
    assert not any("INSERT" in " ".join(c) for c in calls)


def test_reissue_imtls_certs_skips_already_annotated() -> None:
    issued_payload = {"data": {"certificate": "C", "private_key": "K", "issuing_ca": "A"}}

    def script(args):
        joined = " ".join(args)
        if "secret vault-secret" in joined:
            return (True, base64.b64encode(b"hvs.x").decode(), "")
        if "get svc" in joined:
            return (True, "edgevault ", "")
        if "items[?(@.data.server\\.crt)]" in joined:
            return (True, "alpha-imtls-secret ", "")
        if "annotations.sddc-reissued" in joined:
            return (True, "true", "")
        return (True, json.dumps(issued_payload), "")

    calls, fake = _kube(script)
    with patch.object(kmod, "kubectl_cmd", side_effect=fake):
        status = _reissue_dapo_imtls_certs("/tmp/kc")
    assert "reissued=0 skipped(annotated)=1" in status
    assert not any("pki/eo/issue" in " ".join(c) for c in calls)
