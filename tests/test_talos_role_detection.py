"""Regression: control-plane role must come from config membership,
not a VM-name prefix.

dap-staging's CP VMs are `k8s-dap-control-*`; a `startswith("k8s-control")`
check misclassified them as workers, so they got a worker machineconfig
(no CA) and deadlocked pre-bootstrap (apid couldn't sign certs, dialed
trustd at the VIP → "no route to host"). This pins the correct behavior.
"""

from __future__ import annotations

import sddc.cli  # noqa: F401
from sddc.commands.talos import _etcd_running, control_plane_names
from sddc.config import load_cluster_config
from tests.test_cluster_config_schema import REAL_CONFIG_DIR

_ETCD_HEADER = "NODE          SERVICE   STATE       HEALTH   LAST CHANGE   LAST EVENT"


def test_etcd_running_rejects_preparing_running_pre_state() -> None:
    """The exact false-positive: un-bootstrapped etcd whose LAST EVENT
    text contains the word 'Running'."""
    out = _ETCD_HEADER + "\n10.10.1.131   etcd      Preparing   ?        12m ago       Running pre state"
    assert _etcd_running(out) is False


def test_etcd_running_accepts_running_ok() -> None:
    out = _ETCD_HEADER + "\n10.10.1.131   etcd      Running     OK       3m ago        Health check successful"
    assert _etcd_running(out) is True


def test_etcd_running_empty_or_missing() -> None:
    assert _etcd_running("") is False
    assert _etcd_running(_ETCD_HEADER) is False


def test_dap_staging_control_plane_detected_by_membership() -> None:
    cfg = load_cluster_config(str(REAL_CONFIG_DIR), cluster="dap-staging")
    cps = control_plane_names(cfg)
    assert cps == {"k8s-dap-control-1", "k8s-dap-control-2", "k8s-dap-control-3"}
    # The exact bug: the old prefix check would mark these as workers.
    for n in cps:
        assert not n.startswith("k8s-control"), n
    # Workers must NOT be in the CP set.
    workers = {w["name"] for w in cfg["vms"]["workers"]}
    assert cps.isdisjoint(workers)
    assert workers == {f"k8s-dap-worker-{i}" for i in range(1, 6)}


def test_lab_current_control_plane_still_detected() -> None:
    cfg = load_cluster_config(str(REAL_CONFIG_DIR))  # default = lab-current
    assert control_plane_names(cfg) == {"k8s-control-1", "k8s-control-2", "k8s-control-3"}


def test_empty_config_has_no_control_plane() -> None:
    assert control_plane_names({}) == set()
    assert control_plane_names({"vms": {"workers": [{"name": "w1"}]}}) == set()
