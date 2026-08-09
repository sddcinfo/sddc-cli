"""Hermetic tests for the orphaned stateful-PVC wipe.

`uninstall_portal` (install-upgrade.sh retry path) keeps PVCs; the next
`helm --install` regenerates bitnami passwords → stale PVC data (old
password) makes postgresql-repmgr crash-loop on `FATAL: password
authentication failed for user "repmgr"`, every db-init hangs, Keycloak
+ the IAM tier never come up. The wipe deletes those PVCs (skipped on a
true in-place resume) so the chart re-inits clean.
"""

from __future__ import annotations

import sddc.cli  # noqa: F401  (resolves command registration, repo convention)
import sddc.tools.kubectl as kmod
from sddc.commands.dapo import _wipe_orphaned_portal_pvcs
from sddc.commands.dapo._core import PORTAL_STATEFUL, _portal_release_deployed


def _fake_kubectl(script):
    """script: callable(args) -> (ok, stdout, stderr); records calls."""
    calls: list[list[str]] = []

    def fake(args, timeout=None, kubeconfig=None):
        calls.append(list(args))
        return script(args)

    return fake, calls


def test_portal_stateful_covers_the_known_bitnami_charts() -> None:
    pvc_prefixes = {p for p, _ in PORTAL_STATEFUL}
    assert "data-postgresql-postgresql-" in pvc_prefixes  # the repmgr blocker
    assert "data-edgevault-" in pvc_prefixes
    assert "datadir-nats-jetstream-" in pvc_prefixes
    assert "opensearch-data-dsp-portal-opensearch-" in pvc_prefixes


def test_release_deployed_true_only_on_deployed_status(monkeypatch) -> None:
    fake, _ = _fake_kubectl(lambda a: (True, "superseded\ndeployed\n", ""))
    monkeypatch.setattr(kmod, "kubectl_cmd", fake)
    assert _portal_release_deployed("kube", "dapp") is True

    fake2, _ = _fake_kubectl(lambda a: (True, "pending-install\nfailed\n", ""))
    monkeypatch.setattr(kmod, "kubectl_cmd", fake2)
    assert _portal_release_deployed("kube", "dapp") is False

    fake3, _ = _fake_kubectl(lambda a: (False, "", "err"))
    monkeypatch.setattr(kmod, "kubectl_cmd", fake3)
    assert _portal_release_deployed("kube", "dapp") is False


def test_wipe_skipped_on_true_in_place_resume(monkeypatch) -> None:
    # release deployed → must NOT touch any PVC
    fake, calls = _fake_kubectl(lambda a: (True, "deployed\n", ""))
    monkeypatch.setattr(kmod, "kubectl_cmd", fake)
    assert _wipe_orphaned_portal_pvcs("kube", "dapp") == []
    assert not any("delete" in c for c in calls)


def test_wipe_deletes_matching_pvcs_and_derives_pod_names(monkeypatch) -> None:
    pvc_list = (
        "data-postgresql-postgresql-0\n"
        "data-postgresql-postgresql-1\n"
        "datadir-nats-jetstream-0\n"
        "opensearch-data-dsp-portal-opensearch-0\n"
        "data-edgevault-0\n"
        "some-unrelated-pvc\n"
    )

    def script(args):
        if "secret" in args:  # _portal_release_deployed → not deployed
            return (True, "uninstalled\n", "")
        if "get" in args and "pvc" in args:  # PVC listing
            return (True, pvc_list, "")
        return (True, "", "")  # delete calls

    fake, calls = _fake_kubectl(script)
    monkeypatch.setattr(kmod, "kubectl_cmd", fake)
    wiped = _wipe_orphaned_portal_pvcs("kube", "dapp")

    assert "data-postgresql-postgresql-0" in wiped
    assert "data-postgresql-postgresql-1" in wiped
    assert "datadir-nats-jetstream-0" in wiped
    assert "opensearch-data-dsp-portal-opensearch-0" in wiped
    assert "data-edgevault-0" in wiped
    assert "some-unrelated-pvc" not in wiped

    flat = [" ".join(c) for c in calls]
    # PVC deleted
    assert any("delete pvc data-postgresql-postgresql-0" in f for f in flat)
    # corresponding StatefulSet pod force-deleted (prefix-swapped name)
    assert any("delete pod postgresql-postgresql-0" in f and "--force" in f for f in flat)
    assert any("delete pod nats-jetstream-0" in f for f in flat)
    assert any("delete pod dsp-portal-opensearch-0" in f for f in flat)
    assert any("delete pod edgevault-0" in f for f in flat)


def test_wipe_idempotent_when_no_matching_pvcs(monkeypatch) -> None:
    def script(args):
        if "secret" in args:
            return (True, "uninstalled\n", "")
        return (True, "kube-root-ca.crt\nunrelated\n", "")

    fake, calls = _fake_kubectl(script)
    monkeypatch.setattr(kmod, "kubectl_cmd", fake)
    assert _wipe_orphaned_portal_pvcs("kube", "dapp") == []
    assert not any("delete pvc" in " ".join(c) for c in calls)
