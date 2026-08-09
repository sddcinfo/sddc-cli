"""Hermetic tests for the docker-secret registry pull-secret ensure.

install-upgrade.sh doesn't create `docker-secret`; an earlier
checkpoint-skipped phase did. On a loader-resume into a recreated
namespace it's gone → every pod ImagePullBackOff
(FailedToRetrieveImagePullSecret). The prep step recreates it
deterministically from the registry creds install.py already holds.
"""

from __future__ import annotations

import sddc.cli  # noqa: F401  (resolves command registration, repo convention)
import sddc.tools.kubectl as kmod
from sddc.commands.dapo import _ensure_registry_pull_secret


def test_idempotent_upsert_deletes_then_creates_with_correct_args(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake(args, timeout=None, kubeconfig=None):
        calls.append(list(args))
        return (True, "", "")

    monkeypatch.setattr(kmod, "kubectl_cmd", fake)
    _ensure_registry_pull_secret("kube", "dapp", "registry.sddc.info", "dap", "s3cr3t")

    assert len(calls) == 2
    # 1) idempotent delete (no-op if absent)
    assert calls[0][:5] == ["-n", "dapp", "delete", "secret", "docker-secret"]
    assert "--ignore-not-found" in calls[0]
    # 2) recreate as a docker-registry secret with the registry creds
    c = calls[1]
    assert c[:6] == ["-n", "dapp", "create", "secret", "docker-registry", "docker-secret"]
    assert "--docker-server=registry.sddc.info" in c
    assert "--docker-username=dap" in c
    assert "--docker-password=s3cr3t" in c


def test_namespace_and_name_propagate(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        kmod, "kubectl_cmd", lambda a, timeout=None, kubeconfig=None: (calls.append(list(a)), (True, "", ""))[1]
    )
    _ensure_registry_pull_secret("k", "dapo", "reg.x", "u", "p", name="pull-sec")
    assert all("pull-sec" in c for c in calls)
    assert all(c[1] == "dapo" for c in calls)
