"""Hermetic tests for the DAP-namespace Pod Security gate.

Regression: DAP injects an hzp-iam-proxy-init container needing
NET_ADMIN/NET_RAW. The Talos cluster default PodSecurity is `baseline`,
which rejects that - so Postgres/NATS/etc. never get pods and the whole
install deadlocks on db-init waits (observed: dapp stuck 23 min, 0 infra
pods, FailedCreate "violates PodSecurity baseline"). `sddc dapo install`
must pin both DAP namespaces to `privileged` BEFORE install-upgrade.sh
creates any workload. No cluster, no kubectl: kubectl_cmd is patched.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

import sddc.cli  # noqa: F401  (resolves command registration, repo convention)
from sddc.commands.dapo import install as inst
from sddc.output import SddcError

PRIV = "pod-security.kubernetes.io/enforce=privileged"


def _calls_recorder():
    calls: list[list[str]] = []

    def fake(args, timeout=None, kubeconfig=None):
        calls.append(list(args))
        # create namespace -> ok; label -> ok
        return True, "", ""

    return calls, fake


def test_creates_and_labels_namespace_privileged() -> None:
    calls, fake = _calls_recorder()
    with patch.object(inst, "kubectl_cmd", side_effect=fake):
        inst._ensure_dap_namespace_privileged("dapp", "/tmp/kc")
    assert calls[0][:2] == ["create", "namespace"]
    assert calls[0][2] == "dapp"
    label = calls[1]
    assert label[:3] == ["label", "namespace", "dapp"]
    assert PRIV in label
    assert "pod-security.kubernetes.io/warn=privileged" in label
    assert "pod-security.kubernetes.io/audit=privileged" in label
    assert "--overwrite" in label


def test_existing_namespace_is_tolerated() -> None:
    seq = [
        (False, "", 'namespaces "dapo" already exists (AlreadyExists)'),
        (True, "", ""),  # label succeeds
    ]

    def fake(args, timeout=None, kubeconfig=None):
        return seq.pop(0)

    with patch.object(inst, "kubectl_cmd", side_effect=fake):
        inst._ensure_dap_namespace_privileged("dapo", "/tmp/kc")  # must NOT raise


def test_create_hard_failure_raises() -> None:
    def fake(args, timeout=None, kubeconfig=None):
        return False, "", "connection refused to apiserver"

    with patch.object(inst, "kubectl_cmd", side_effect=fake):
        with pytest.raises(SddcError, match="Could not create namespace"):
            inst._ensure_dap_namespace_privileged("dapp", "/tmp/kc")


def test_label_failure_raises() -> None:
    seq = [(True, "", ""), (False, "", "forbidden: cannot patch namespaces")]

    def fake(args, timeout=None, kubeconfig=None):
        return seq.pop(0)

    with patch.object(inst, "kubectl_cmd", side_effect=fake):
        with pytest.raises(SddcError, match="privileged Pod Security"):
            inst._ensure_dap_namespace_privileged("dapp", "/tmp/kc")
