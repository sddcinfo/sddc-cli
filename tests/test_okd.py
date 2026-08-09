"""Hermetic tests for sddc.commands.okd / sddc.tools.openshift.

No network, no real cluster. Exercises the pure helpers: matrix
selection, manifest image extraction, DNS gate logic, the additive
config block + idempotent no-clobber merge, the digest-pin
pass-through, and the install/agent config rendering.
"""

from __future__ import annotations

import base64
import datetime
import json
import subprocess
from pathlib import Path

import pytest
import yaml

import sddc.cli as cli_mod
import sddc.commands.okd as okd_mod
from sddc.commands.okd import (
    _UP_PHASES,
    OKD_CLUSTER,
    _classify_csr,
    _deep_merge_keep,
    _default_okd_block,
    _expected_node_identities,
    _inputs_hash,
    _manifest_image_refs,
    _parse_csr,
    _pull_secret,
    backup_set_complete,
    classify_data_device,
    device_signature_decision,
    etcd_move_preconditions,
    etcd_optane_eligible_at,
    ip_in,
    load_okd_matrix,
    matrix_image_refs,
    optane_layout_plan,
    pin_manifest,
    render_agent_config,
    render_ceph_cluster,
    render_etcd_mc,
    render_install_config,
    render_kubeletconfig,
    render_metallb_pool,
    render_reference_vm,
    render_storage_stack,
    render_vm_ns_quota,
    select_matrix_row,
)
from sddc.output import SddcError
from sddc.tools.openshift import resolve_image_digest


def test_okd_command_registered() -> None:
    assert "okd" in cli_mod.cli.commands
    sub = set(cli_mod.cli.commands["okd"].commands)
    assert {
        "bootstrap-tools",
        "preflight",
        "config-init",
        "gen-iso",
        "boot",
        "wait-bootstrap",
        "approve-csrs",
        "wait-install",
        "post-install",
        "capacity-policy",
        "deploy-ceph",
        "deploy-metallb",
        "deploy-kubevirt",
        "verify",
        "up",
    }.issubset(sub)


def test_matrix_loads_and_default_row_selectable() -> None:
    m = load_okd_matrix()
    name, row = select_matrix_row(m, None)
    assert name == m["default_okd"]
    assert row["okd"]["release_image"].startswith("quay.io/okd/")
    assert row["rook_ceph"]["openshift"]["rgw_gateway_port"] >= 1024


def test_select_matrix_row_rejects_unknown() -> None:
    with pytest.raises(SddcError):
        select_matrix_row(load_okd_matrix(), "0.0-nope")


def test_matrix_image_refs_names_ceph_and_release() -> None:
    _, row = select_matrix_row(load_okd_matrix(), None)
    refs = matrix_image_refs(row)
    assert "rook_ceph.ceph" in refs
    assert "okd.release" in refs


def test_manifest_image_refs_parses_yaml(monkeypatch, tmp_path: Path) -> None:
    manifest = tmp_path / "op.yaml"
    manifest.write_text(
        "spec:\n"
        "  containers:\n"
        "  - name: a\n"
        "    image: quay.io/example/a:v1\n"
        "  - image: 'docker.io/example/b:v2'\n"
        "  - image: {{ .templated }}\n"
    )

    class _Resp:
        def __init__(self, data: bytes) -> None:
            self._data = data

        def read(self) -> bytes:
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda url, timeout=60: _Resp(manifest.read_bytes()),
    )
    refs = _manifest_image_refs("http://ignored/op.yaml")
    assert refs == ["quay.io/example/a:v1", "docker.io/example/b:v2"]


def test_resolve_image_digest_passthrough_when_already_pinned() -> None:
    pinned = "quay.io/ceph/ceph@sha256:" + "a" * 64
    ok, ref = resolve_image_digest(pinned)
    assert ok and ref == pinned


def test_ip_in() -> None:
    assert ip_in("10.10.1.40")
    assert not ip_in("not-an-ip")


def test_default_block_shape_and_decisions() -> None:
    block = _default_okd_block(None)
    o = block["okd"]
    assert o["api_vip"].endswith(".40")
    assert o["ingress_vip"].endswith(".41")
    assert o["metallb"]["pool_start"].endswith(".42")
    assert o["metallb"]["pool_end"].endswith(".49")
    assert o["etcd_placement"] == "optane-day2"
    assert len(o["nodes"]) == 3
    assert o["rendezvous_ip"] == o["nodes"][0]["os_ip"]
    # rootDeviceHints is deliberately empty until preflight reports disks.
    assert all(n["root_device_hint"] == {} for n in o["nodes"])


def test_deep_merge_keep_never_clobbers() -> None:
    existing = {"okd": {"api_vip": "10.10.1.99", "nodes": [{"name": "node1"}]}}
    incoming = {"okd": {"api_vip": "10.10.1.40", "ingress_vip": "10.10.1.41"}, "cluster": {"name": "okd-lab"}}
    _deep_merge_keep(existing, incoming)
    # Existing hand-edited value survives; only missing keys are filled.
    assert existing["okd"]["api_vip"] == "10.10.1.99"
    assert existing["okd"]["ingress_vip"] == "10.10.1.41"
    assert existing["cluster"]["name"] == "okd-lab"


def test_config_init_idempotent_against_a_copy(tmp_path: Path) -> None:
    """config-init merged twice into a copied config is a fixed point."""
    src = Path(__file__).resolve().parent.parent / "config" / "cluster-config.json"
    doc = json.loads(src.read_text())
    block = _default_okd_block(None)

    clusters = doc.setdefault("clusters", {})
    clusters[OKD_CLUSTER] = json.loads(json.dumps(block))
    first = json.dumps(doc, sort_keys=True)
    _deep_merge_keep(clusters[OKD_CLUSTER], block)
    second = json.dumps(doc, sort_keys=True)
    assert first == second
    # Sibling clusters are untouched.
    assert "lab-current" in clusters and "dap-staging" in clusters


# --- PR2: gen-iso config rendering -----------------------------------------


def _okd_block_with_hints() -> dict:
    o = _default_okd_block(None)["okd"]
    for i, n in enumerate(o["nodes"]):
        n["root_device_hint"] = {"serialNumber": f"M2SERIAL{i}"}
    return o


def test_render_install_config_compact_baremetal(monkeypatch) -> None:
    monkeypatch.setattr(okd_mod, "get_credential", lambda k: "ssh-ed25519 AAAA test" if k == "OKD_SSH_PUBKEY" else None)
    o = _okd_block_with_hints()
    doc = yaml.safe_load(render_install_config(o))
    assert doc["controlPlane"]["replicas"] == 3
    assert doc["compute"][0]["replicas"] == 0
    assert doc["platform"]["baremetal"]["apiVIPs"] == [o["api_vip"]]
    assert doc["platform"]["baremetal"]["ingressVIPs"] == [o["ingress_vip"]]
    assert doc["networking"]["networkType"] == "OVNKubernetes"
    # Community fake pull secret (no Red Hat subscription).
    assert "fake" in doc["pullSecret"]


def test_render_install_config_requires_ssh_key(monkeypatch) -> None:
    monkeypatch.setattr(okd_mod, "get_credential", lambda k: None)
    with pytest.raises(SddcError, match="OKD_SSH_PUBKEY"):
        render_install_config(_okd_block_with_hints())


def test_render_agent_config_requires_root_device_hint() -> None:
    o = _default_okd_block(None)["okd"]  # hints empty
    with pytest.raises(SddcError, match="root_device_hint unset"):
        render_agent_config(o)


def test_render_agent_config_rendezvous_and_macs() -> None:
    o = _okd_block_with_hints()
    doc = yaml.safe_load(render_agent_config(o))
    assert doc["kind"] == "AgentConfig"
    assert doc["rendezvousIP"] == o["rendezvous_ip"]
    assert len(doc["hosts"]) == 3
    assert all(h["role"] == "master" for h in doc["hosts"])
    assert doc["hosts"][0]["interfaces"][0]["macAddress"] == o["nodes"][0]["os_mac"]
    assert doc["hosts"][0]["rootDeviceHints"] == {"serialNumber": "M2SERIAL0"}


def test_inputs_hash_is_deterministic_and_sensitive() -> None:
    a = _inputs_hash("install", "agent", "4.21")
    assert a == _inputs_hash("install", "agent", "4.21")
    assert a != _inputs_hash("install", "agent", "4.22")
    assert a != _inputs_hash("install2", "agent", "4.21")


def test_pull_secret_defaults_to_community_fake(monkeypatch) -> None:
    monkeypatch.setattr(okd_mod, "get_credential", lambda k: None)
    assert "fake" in _pull_secret()
    monkeypatch.setattr(okd_mod, "get_credential", lambda k: '{"auths":{"real":{}}}')
    assert _pull_secret() == '{"auths":{"real":{}}}'


# --- PR3: identity-validated CSR approval ----------------------------------


def _have_openssl() -> bool:
    return subprocess.run(["which", "openssl"], capture_output=True).returncode == 0


def _make_csr_b64(cn: str, san: str | None, tmp_path: Path) -> str:
    """Generate a real PEM CSR via openssl and return its base64 (as k8s stores it)."""
    key = tmp_path / "k.pem"
    csr = tmp_path / "c.pem"
    cmd = [
        "openssl",
        "req",
        "-new",
        "-nodes",
        "-newkey",
        "rsa:2048",
        "-keyout",
        str(key),
        "-subj",
        f"/CN={cn}",
        "-out",
        str(csr),
    ]
    if san:
        cmd += ["-addext", f"subjectAltName={san}"]
    subprocess.run(cmd, check=True, capture_output=True)
    return base64.b64encode(csr.read_bytes()).decode()


def _ids() -> dict:
    return _expected_node_identities(_default_okd_block(None)["okd"])


def test_parse_csr_extracts_cn_and_sans(tmp_path: Path) -> None:
    if not _have_openssl():
        pytest.skip("openssl not available")
    b64 = _make_csr_b64("system:node:node1", "DNS:node1,IP:10.10.1.21", tmp_path)
    cn, dns, ips = _parse_csr(b64)
    assert cn == "system:node:node1"
    assert dns == ["node1"]
    assert ips == ["10.10.1.21"]


def test_classify_client_csr_approved(tmp_path: Path) -> None:
    if not _have_openssl():
        pytest.skip("openssl not available")
    csr = {
        "metadata": {"name": "csr-1"},
        "spec": {
            "signerName": "kubernetes.io/kube-apiserver-client-kubelet",
            "username": "system:serviceaccount:openshift-machine-config-operator:node-bootstrapper",
            "groups": ["system:node-bootstrapper", "system:authenticated"],
            "request": _make_csr_b64("system:node:node1", None, tmp_path),
        },
    }
    decision, _ = _classify_csr(csr, _ids())
    assert decision == "client"


def test_classify_serving_csr_approved(tmp_path: Path) -> None:
    if not _have_openssl():
        pytest.skip("openssl not available")
    csr = {
        "metadata": {"name": "csr-2"},
        "spec": {
            "signerName": "kubernetes.io/kubelet-serving",
            "username": "system:node:node2",
            "groups": ["system:nodes"],
            "request": _make_csr_b64("system:node:node2", "DNS:node2,IP:10.10.1.22", tmp_path),
        },
    }
    decision, _ = _classify_csr(csr, _ids())
    assert decision == "serving"


def test_classify_rejects_unknown_node(tmp_path: Path) -> None:
    if not _have_openssl():
        pytest.skip("openssl not available")
    csr = {
        "metadata": {"name": "csr-evil"},
        "spec": {
            "signerName": "kubernetes.io/kube-apiserver-client-kubelet",
            "username": "system:serviceaccount:openshift-machine-config-operator:node-bootstrapper",
            "groups": ["system:node-bootstrapper"],
            "request": _make_csr_b64("system:node:rogue99", None, tmp_path),
        },
    }
    decision, reason = _classify_csr(csr, _ids())
    assert decision == "reject"
    assert "mismatch" in reason


def test_classify_rejects_serving_san_spoof(tmp_path: Path) -> None:
    if not _have_openssl():
        pytest.skip("openssl not available")
    # node3 requests a serving cert but smuggles a SAN for another IP.
    csr = {
        "metadata": {"name": "csr-spoof"},
        "spec": {
            "signerName": "kubernetes.io/kubelet-serving",
            "username": "system:node:node3",
            "groups": ["system:nodes"],
            "request": _make_csr_b64("system:node:node3", "DNS:node3,IP:10.10.1.99", tmp_path),
        },
    }
    decision, reason = _classify_csr(csr, _ids())
    assert decision == "reject"
    assert "SAN mismatch" in reason


def test_classify_rejects_foreign_signer(tmp_path: Path) -> None:
    if not _have_openssl():
        pytest.skip("openssl not available")
    csr = {
        "metadata": {"name": "csr-x"},
        "spec": {
            "signerName": "example.com/some-other-signer",
            "username": "system:node:node1",
            "groups": [],
            "request": _make_csr_b64("system:node:node1", None, tmp_path),
        },
    }
    decision, _ = _classify_csr(csr, _ids())
    assert decision == "reject"


# --- PR4: capacity-policy + Optane layout + Ceph render --------------------


def test_classify_data_device() -> None:
    assert classify_data_device("INTEL SSDPED1K750GA (P4800X)") == "fast"
    assert classify_data_device("Dell Express Flash Optane") == "fast"
    assert classify_data_device("Samsung SSD 960 EVO 500GB") == "bulk"
    assert classify_data_device("WDC Blue SN570") is None


def test_optane_layout_plan_optane_day2() -> None:
    assert optane_layout_plan([700], "optane-day2")[0] == "create-2ns"
    assert optane_layout_plan([32, 670], "optane-day2")[0] == "exists"
    # 2 namespaces but neither ~32GiB → never silently re-namespace.
    assert optane_layout_plan([300, 370], "optane-day2")[0] == "abort"
    assert optane_layout_plan([1, 2, 3], "optane-day2")[0] == "abort"


def test_optane_layout_plan_m2() -> None:
    assert optane_layout_plan([700], "m2")[0] == "exists"
    assert optane_layout_plan([], "m2")[0] == "create-1ns"
    assert optane_layout_plan([32, 670], "m2")[0] == "abort"


def test_device_signature_decision_never_wipes() -> None:
    assert device_signature_decision("", False)[0] == "create"
    assert device_signature_decision("ceph_bluestore", True)[0] == "noop"
    # Signature present but no healthy owning cluster → abort, never zap.
    assert device_signature_decision("ceph_bluestore", False)[0] == "abort"
    assert device_signature_decision("LVM2_member", False)[0] == "abort"


def test_render_kubeletconfig_targets_master_mcp() -> None:
    doc = yaml.safe_load(render_kubeletconfig())
    assert doc["kind"] == "KubeletConfig"
    sel = doc["spec"]["machineConfigPoolSelector"]["matchLabels"]
    assert "pools.operator.machineconfiguration.openshift.io/master" in sel
    assert doc["spec"]["kubeletConfig"]["systemReserved"]["memory"] == "2Gi"


def test_render_vm_ns_quota_has_quota_and_limitrange() -> None:
    kinds = {yaml.safe_load(d)["kind"] for d in render_vm_ns_quota().split("\n---\n")}
    assert {"Namespace", "LimitRange", "ResourceQuota"} == kinds


def _lock_stub() -> dict:
    return {
        "okd_version": "4.21",
        "images": {
            "rook_ceph.operator": "docker.io/rook/ceph@sha256:" + "a" * 64,
            "rook_ceph.ceph": "quay.io/ceph/ceph@sha256:" + "b" * 64,
        },
        "matrix_row": {"rook_ceph": {"chart_repo": "https://charts.rook.io/release", "chart_version": "v1.19.5"}},
    }


def test_render_ceph_cluster_explicit_devices_no_cleanup() -> None:
    devs = {
        "node1": {
            "fast": {"by_id": "/dev/disk/by-id/nvme-eui.fast1"},
            "bulk": {"by_id": "/dev/disk/by-id/nvme-eui.bulk1"},
        }
    }
    doc = yaml.safe_load(render_ceph_cluster(_lock_stub(), devs))
    assert doc["spec"]["storage"]["useAllDevices"] is False
    # No cleanupPolicy anywhere - Rook must never auto-zap.
    assert "cleanupPolicy" not in doc["spec"]
    n0 = doc["spec"]["storage"]["nodes"][0]
    classes = {d["config"]["deviceClass"] for d in n0["devices"]}
    assert classes == {"fast", "bulk"}
    assert doc["spec"]["cephVersion"]["image"].startswith("quay.io/ceph/ceph@sha256:")


def test_render_storage_stack_rgw_port_and_cdi_profile() -> None:
    docs = [yaml.safe_load(d) for d in render_storage_stack(_default_okd_block(None)["okd"]).split("\n---\n")]
    by_kind = {}
    for d in docs:
        by_kind.setdefault(d["kind"], []).append(d)
    obj = by_kind["CephObjectStore"][0]
    assert obj["spec"]["gateway"]["port"] == 8080  # >1024 on OpenShift
    prof = by_kind["StorageProfile"][0]
    cps = prof["spec"]["claimPropertySets"][0]
    assert cps["accessModes"] == ["ReadWriteMany"] and cps["volumeMode"] == "Block"
    scs = {s["metadata"]["name"] for s in by_kind["StorageClass"]}
    assert {"ceph-block-fast", "ceph-block-bulk", "cephfs"} == scs


# --- PR5: MetalLB / KubeVirt / verify / up ---------------------------------


def test_pin_manifest_rewrites_known_repos_only() -> None:
    locked = {
        "a": "quay.io/metallb/controller@sha256:" + "1" * 64,
        "b": "quay.io/metallb/speaker@sha256:" + "2" * 64,
    }
    text = (
        "spec:\n"
        "  containers:\n"
        "  - name: controller\n"
        "    image: quay.io/metallb/controller:v0.15.3\n"
        "  - image: quay.io/metallb/speaker:v0.15.3\n"
        "  - image: registry.example.com/unrelated:1.0\n"
    )
    out = pin_manifest(text, locked)
    assert "quay.io/metallb/controller@sha256:" + "1" * 64 in out
    assert "quay.io/metallb/speaker@sha256:" + "2" * 64 in out
    # Unknown repos are left untouched (bootstrap-tools already gated).
    assert "registry.example.com/unrelated:1.0" in out
    # Indentation preserved: controller is a mapping value (4-space, no
    # dash); speaker is a list item (2-space + "- ").
    assert "    image: quay.io/metallb/controller@sha256:" in out
    assert "  - image: quay.io/metallb/speaker@sha256:" in out


def test_render_metallb_pool_uses_config_range() -> None:
    o = _default_okd_block(None)["okd"]
    docs = {yaml.safe_load(d)["kind"]: yaml.safe_load(d) for d in render_metallb_pool(o).split("\n---\n")}
    assert docs["IPAddressPool"]["spec"]["addresses"] == [f"{o['metallb']['pool_start']}-{o['metallb']['pool_end']}"]
    assert docs["L2Advertisement"]["spec"]["ipAddressPools"] == ["okd-pool"]


def test_reference_vm_is_rwx_block_on_fast() -> None:
    vm = yaml.safe_load(render_reference_vm())
    dv = vm["spec"]["dataVolumeTemplates"][0]["spec"]["storage"]
    assert dv["storageClassName"] == "ceph-block-fast"
    assert dv["accessModes"] == ["ReadWriteMany"]
    assert dv["volumeMode"] == "Block"


def test_etcd_optane_eligible_at_adds_24h() -> None:
    assert etcd_optane_eligible_at("2026-05-17T10:00:00Z") == "2026-05-18T10:00:00+00:00"
    assert "unknown" in etcd_optane_eligible_at(None)
    assert "unknown" in etcd_optane_eligible_at("not-a-time")


def test_up_phase_order_excludes_etcd_optane() -> None:
    labels = [p[0] for p in _UP_PHASES]
    args = [" ".join(p[1]) for p in _UP_PHASES]
    assert labels[0] == "P0 bootstrap-tools"
    assert labels[-1] == "P12 verify"
    # The hard-gated day-2 etcd move must NEVER be in the cold-start path.
    assert not any("etcd-optane" in a for a in args)
    # Every plan phase P0..P12 is represented (P0 legitimately appears
    # twice: bootstrap-tools, then preflight after the P1 config it reads).
    nums = sorted({int(lbl.split()[0][1:]) for lbl in labels})
    assert nums == list(range(13))
    # Hard dependency: config-init must precede preflight (preflight
    # loads the clusters.okd-lab block that config-init writes).
    assert args.index("config-init") < args.index("preflight")


# --- PR6: day-2 etcd-optane ------------------------------------------------

_NOW = datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC)


def test_etcd_optane_command_registered() -> None:
    assert "etcd-optane" in cli_mod.cli.commands["okd"].commands


def test_etcd_move_preconditions_all_pass() -> None:
    ok, _ = etcd_move_preconditions(_NOW, "2026-05-01T00:00:00Z", 3, [], True)
    assert ok


def test_etcd_move_preconditions_blocks_before_24h() -> None:
    # install completed 1h before "now" → before first cert-rotation.
    ok, reason = etcd_move_preconditions(_NOW, "2026-05-31T23:00:00Z", 3, [], True)
    assert not ok and "cert-rotation" in reason


def test_etcd_move_preconditions_requires_quorum_and_health() -> None:
    assert not etcd_move_preconditions(_NOW, "2026-05-01T00:00:00Z", 2, [], True)[0]
    assert not etcd_move_preconditions(_NOW, "2026-05-01T00:00:00Z", 3, ["etcd"], True)[0]
    assert not etcd_move_preconditions(_NOW, "2026-05-01T00:00:00Z", 3, [], False)[0]
    assert not etcd_move_preconditions(_NOW, None, 3, [], True)[0]


def test_backup_set_complete_requires_both_artifacts() -> None:
    assert backup_set_complete(["snapshot_2026.db", "static_kuberesources_2026.tar.gz"])
    assert not backup_set_complete(["snapshot_2026.db"])
    assert not backup_set_complete(["static_kuberesources_2026.tar.gz"])
    assert not backup_set_complete([])


def test_render_etcd_mc_master_pool_and_by_id() -> None:
    by_id = "/dev/disk/by-id/nvme-eui.optane-ns1"
    doc = yaml.safe_load(render_etcd_mc(by_id))
    assert doc["kind"] == "MachineConfig"
    assert doc["metadata"]["labels"]["machineconfiguration.openshift.io/role"] == "master"
    units = {u["name"]: u["contents"] for u in doc["spec"]["config"]["systemd"]["units"]}
    assert "var-lib-etcd.mount" in units
    assert by_id in units["var-lib-etcd.mount"]
    # Format is guarded (only mkfs if not already xfs) → idempotent.
    files = doc["spec"]["config"]["storage"]["files"]
    payload = base64.b64decode(files[0]["contents"]["source"].split(",", 1)[1]).decode()
    assert "grep -q xfs" in payload and "mkfs.xfs" in payload
