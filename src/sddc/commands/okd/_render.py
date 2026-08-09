"""YAML renderers for the okd build (pure, hermetic, unit-tested).

Every ``render_*`` function returns a deterministic manifest string and
performs no I/O. Split out of the command modules so the renderers can
be tested without a network or a real cluster.
"""

from __future__ import annotations

import yaml  # type: ignore[import-untyped]

from sddc.commands.okd._core import ROOK_NS, VM_NS, _pull_secret, get_credential
from sddc.output import SddcError

# Reserve CPU/mem for kube + etcd + OVN + Ceph on the combined nodes
# (128GB / 8c16t each). Conservative for a compact HCI cluster so VM /
# Ceph-recovery load can never starve the API server or etcd.
_KUBELET_SYSTEM_RESERVED = {"cpu": "1000m", "memory": "2Gi", "ephemeral-storage": "2Gi"}
_KUBELET_KUBE_RESERVED = {"cpu": "2000m", "memory": "8Gi", "ephemeral-storage": "2Gi"}


def render_install_config(o: dict) -> str:
    """install-config.yaml for a 3-node compact baremetal agent install."""
    ssh_key = get_credential("OKD_SSH_PUBKEY")
    if not ssh_key:
        raise SddcError("OKD_SSH_PUBKEY not set - `sddc creds set OKD_SSH_PUBKEY` before gen-iso.")
    doc = {
        "apiVersion": "v1",
        "baseDomain": o["base_domain"],
        "metadata": {"name": o["cluster_name"]},
        "compute": [{"name": "worker", "replicas": 0}],
        "controlPlane": {"name": "master", "replicas": 3},
        "networking": {
            "networkType": "OVNKubernetes",
            "machineNetwork": [{"cidr": o["machine_cidr"]}],
            "clusterNetwork": [{"cidr": o["cluster_network"], "hostPrefix": o["cluster_network_host_prefix"]}],
            "serviceNetwork": [o["service_network"]],
        },
        "platform": {
            "baremetal": {
                "apiVIPs": [o["api_vip"]],
                "ingressVIPs": [o["ingress_vip"]],
            }
        },
        "pullSecret": _pull_secret(),
        "sshKey": ssh_key.strip(),
    }
    return yaml.safe_dump(doc, sort_keys=False)


def render_agent_config(o: dict) -> str:
    """agent-config.yaml - rendezvous + per-host MAC→rootDeviceHints.

    rootDeviceHints MUST be set per node (the 256GB M.2, not the Optane
    / EVO); an empty hint is a hard failure with the exact remediation.
    """
    hosts = []
    missing = []
    for n in o["nodes"]:
        hint = n.get("root_device_hint") or {}
        if not hint:
            missing.append(n["name"])
            continue
        hosts.append(
            {
                "hostname": n["name"],
                "role": "master",
                "interfaces": [{"name": "primary", "macAddress": n["os_mac"]}],
                "rootDeviceHints": hint,
            }
        )
    if missing:
        raise SddcError(
            f"root_device_hint unset for {missing} - `sddc okd preflight` lists each node's "
            "disks; set the 256GB M.2 serial/wwn in cluster-config.json, then re-run."
        )
    doc = {
        "apiVersion": "v1beta1",
        "kind": "AgentConfig",
        "metadata": {"name": o["cluster_name"]},
        "rendezvousIP": o["rendezvous_ip"],
        "hosts": hosts,
    }
    return yaml.safe_dump(doc, sort_keys=False)


def render_kubeletconfig() -> str:
    """KubeletConfig (master MCP) reserving headroom for system+kube."""
    doc = {
        "apiVersion": "machineconfiguration.openshift.io/v1",
        "kind": "KubeletConfig",
        "metadata": {"name": "okd-compact-reservation"},
        "spec": {
            "machineConfigPoolSelector": {
                "matchLabels": {"pools.operator.machineconfiguration.openshift.io/master": ""}
            },
            "kubeletConfig": {
                "systemReserved": _KUBELET_SYSTEM_RESERVED,
                "kubeReserved": _KUBELET_KUBE_RESERVED,
            },
        },
    }
    return yaml.safe_dump(doc, sort_keys=False)


def render_vm_ns_quota() -> str:
    """VM namespace + LimitRange + ResourceQuota (user workloads capped)."""
    ns = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": VM_NS}}
    limitrange = {
        "apiVersion": "v1",
        "kind": "LimitRange",
        "metadata": {"name": "okd-vm-defaults", "namespace": VM_NS},
        "spec": {
            "limits": [
                {
                    "type": "Container",
                    "default": {"cpu": "1", "memory": "2Gi"},
                    "defaultRequest": {"cpu": "250m", "memory": "512Mi"},
                }
            ]
        },
    }
    quota = {
        "apiVersion": "v1",
        "kind": "ResourceQuota",
        "metadata": {"name": "okd-vm-quota", "namespace": VM_NS},
        "spec": {
            "hard": {"requests.cpu": "16", "requests.memory": "64Gi", "limits.cpu": "24", "limits.memory": "96Gi"}
        },
    }
    return "\n---\n".join(yaml.safe_dump(d, sort_keys=False) for d in (ns, limitrange, quota))


def render_rook_values(lock: dict) -> str:
    """Helm values for the Rook operator on OpenShift (pinned digests)."""
    images = lock["images"]
    op = images.get("rook_ceph.operator", "")
    repo, tag = (op.split("@", 1) + [""])[:2] if op else ("docker.io/rook/ceph", "")
    doc = {
        # Rook-on-OpenShift hard requirements (else CSI/OSDs silently fail).
        "hostpathRequiresPrivileged": True,
        "enableDiscoveryDaemon": False,
        "image": {"repository": repo.split(":")[0], "tag": tag or "v1.19.5"},
        "csi": {"enableRBDSnapshotter": True, "enableCephfsSnapshotter": True},
    }
    return yaml.safe_dump(doc, sort_keys=False)


def render_ceph_cluster(lock: dict, devices_by_node: dict[str, dict]) -> str:
    """CephCluster CR - explicit per-node devices, no cleanupPolicy."""
    ceph_img = lock["images"].get("rook_ceph.ceph", "quay.io/ceph/ceph:v19.2.1")
    nodes = []
    for nname, devs in sorted(devices_by_node.items()):
        entries = []
        if devs.get("fast", {}).get("by_id"):
            entries.append({"fullpath": devs["fast"]["by_id"], "config": {"deviceClass": "fast"}})
        if devs.get("bulk", {}).get("by_id"):
            entries.append({"fullpath": devs["bulk"]["by_id"], "config": {"deviceClass": "bulk"}})
        nodes.append({"name": nname, "devices": entries})
    doc = {
        "apiVersion": "ceph.rook.io/v1",
        "kind": "CephCluster",
        "metadata": {"name": ROOK_NS, "namespace": ROOK_NS},
        "spec": {
            "cephVersion": {"image": ceph_img},
            "dataDirHostPath": "/var/lib/rook",
            "mon": {"count": 3, "allowMultiplePerNode": False},
            "mgr": {"count": 2},
            "dashboard": {"enabled": True},
            # No cleanupPolicy - Rook must NEVER auto-zap a disk here.
            "storage": {"useAllNodes": False, "useAllDevices": False, "nodes": nodes},
        },
    }
    return yaml.safe_dump(doc, sort_keys=False)


def render_storage_stack(o: dict) -> str:
    """Pools + StorageClasses + CephFS + RGW(:8080) + CDI StorageProfile."""
    rgw_port = 8080
    docs: list[dict] = [
        {
            "apiVersion": "ceph.rook.io/v1",
            "kind": "CephBlockPool",
            "metadata": {"name": "fast", "namespace": ROOK_NS},
            "spec": {"deviceClass": "fast", "replicated": {"size": 3}},
        },
        {
            "apiVersion": "ceph.rook.io/v1",
            "kind": "CephBlockPool",
            "metadata": {"name": "bulk", "namespace": ROOK_NS},
            "spec": {"deviceClass": "bulk", "replicated": {"size": 3}},
        },
        {
            "apiVersion": "ceph.rook.io/v1",
            "kind": "CephFilesystem",
            "metadata": {"name": "okdfs", "namespace": ROOK_NS},
            "spec": {
                "metadataPool": {"deviceClass": "bulk", "replicated": {"size": 3}},
                "dataPools": [{"name": "data0", "deviceClass": "bulk", "replicated": {"size": 3}}],
                "metadataServer": {"activeCount": 1, "activeStandby": True},
            },
        },
        {
            "apiVersion": "ceph.rook.io/v1",
            "kind": "CephObjectStore",
            "metadata": {"name": "okd-s3", "namespace": ROOK_NS},
            "spec": {
                "metadataPool": {"deviceClass": "bulk", "replicated": {"size": 3}},
                "dataPool": {"deviceClass": "bulk", "replicated": {"size": 3}},
                # OpenShift: RGW must listen >1024 (default 80 fails).
                "gateway": {"port": rgw_port, "instances": 2},
            },
        },
        {
            "apiVersion": "storage.k8s.io/v1",
            "kind": "StorageClass",
            "metadata": {"name": "ceph-block-fast"},
            "provisioner": f"{ROOK_NS}.rbd.csi.ceph.com",
            "parameters": {
                "clusterID": ROOK_NS,
                "pool": "fast",
                "imageFeatures": "layering",
                "csi.storage.k8s.io/fstype": "ext4",
            },
            "reclaimPolicy": "Delete",
            "allowVolumeExpansion": True,
        },
        {
            "apiVersion": "storage.k8s.io/v1",
            "kind": "StorageClass",
            "metadata": {"name": "ceph-block-bulk"},
            "provisioner": f"{ROOK_NS}.rbd.csi.ceph.com",
            "parameters": {"clusterID": ROOK_NS, "pool": "bulk", "imageFeatures": "layering"},
            "reclaimPolicy": "Delete",
            "allowVolumeExpansion": True,
        },
        {
            "apiVersion": "storage.k8s.io/v1",
            "kind": "StorageClass",
            "metadata": {"name": "cephfs"},
            "provisioner": f"{ROOK_NS}.cephfs.csi.ceph.com",
            "parameters": {"clusterID": ROOK_NS, "fsName": "okdfs", "pool": "okdfs-data0"},
            "reclaimPolicy": "Delete",
            "allowVolumeExpansion": True,
        },
        # CDI StorageProfile: VM DataVolumes on the fast tier get
        # RWX/Block by construction → live-migration works (no implicit
        # filesystem/RWO default).
        {
            "apiVersion": "cdi.kubevirt.io/v1beta1",
            "kind": "StorageProfile",
            "metadata": {"name": "ceph-block-fast"},
            "spec": {"claimPropertySets": [{"accessModes": ["ReadWriteMany"], "volumeMode": "Block"}]},
        },
    ]
    return "\n---\n".join(yaml.safe_dump(d, sort_keys=False) for d in docs)


def render_metallb_pool(o: dict) -> str:
    """IPAddressPool + L2Advertisement for the approved .42-.49 range."""
    m = o["metallb"]
    pool = {
        "apiVersion": "metallb.io/v1beta1",
        "kind": "IPAddressPool",
        "metadata": {"name": "okd-pool", "namespace": "metallb-system"},
        "spec": {"addresses": [f"{m['pool_start']}-{m['pool_end']}"]},
    }
    l2 = {
        "apiVersion": "metallb.io/v1beta1",
        "kind": "L2Advertisement",
        "metadata": {"name": "okd-l2", "namespace": "metallb-system"},
        "spec": {"ipAddressPools": ["okd-pool"]},
    }
    return "\n---\n".join(yaml.safe_dump(d, sort_keys=False) for d in (pool, l2))


def render_reference_vm() -> str:
    """Reference VM/DataVolume on ceph-block-fast - explicit RWX/Block.

    Used by `verify` for the live-migration check and shipped to
    ~/.sddc/okd/examples as the canonical migratable-VM template (does
    NOT rely on any implicit StorageClass default).
    """
    doc = {
        "apiVersion": "kubevirt.io/v1",
        "kind": "VirtualMachine",
        "metadata": {"name": "okd-verify-vm", "namespace": VM_NS},
        "spec": {
            "running": True,
            "template": {
                "spec": {
                    "domain": {
                        "devices": {"disks": [{"name": "root", "disk": {"bus": "virtio"}}]},
                        "resources": {"requests": {"memory": "1Gi"}},
                    },
                    "volumes": [{"name": "root", "dataVolume": {"name": "okd-verify-dv"}}],
                }
            },
            "dataVolumeTemplates": [
                {
                    "metadata": {"name": "okd-verify-dv"},
                    "spec": {
                        "storage": {
                            "storageClassName": "ceph-block-fast",
                            "accessModes": ["ReadWriteMany"],
                            "volumeMode": "Block",
                            "resources": {"requests": {"storage": "6Gi"}},
                        },
                        "source": {"registry": {"url": "docker://quay.io/containerdisks/fedora:latest"}},
                    },
                }
            ],
        },
    }
    return yaml.safe_dump(doc, sort_keys=False)
