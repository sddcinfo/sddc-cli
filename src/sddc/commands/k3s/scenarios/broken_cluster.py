"""Cluster-level demo scenarios.

Each scenario dict is named _<scenario-name>.
Inject/cleanup functions follow the convention inject_<name> / cleanup_<name>.
"""

from __future__ import annotations

import subprocess

from sddc.commands.k3s._core import K3S_NAMESPACE, _run_kubectl_json

_etcd_pressure = {
    "symptoms": "k3s API server is slow; pod scheduling stalls; kubectl commands timeout.",
    "playbook": "1. kubectl get nodes → slow response\n2. Check /var/lib/rancher/k3s/server/db/ for large files\n3. Fix: remove fake files from etcd data directory\n4. systemctl restart k3s",
}


def inject_etcd_pressure() -> None:
    subprocess.run(
        [
            "sudo",
            "sh",
            "-c",
            "for i in $(seq 1 10); do dd if=/dev/urandom of=/var/lib/rancher/k3s/server/db/etcd-fake-$i bs=1M count=10; done",
        ],
        timeout=120,
    )


def cleanup_etcd_pressure() -> None:
    subprocess.run(
        [
            "sudo",
            "rm",
            "-f",
            "/var/lib/rancher/k3s/server/db/etcd-fake-*",
        ],
        timeout=30,
    )


_node_down = {
    "symptoms": "All pods become Pending; node status is NotReady.",
    "playbook": "1. kubectl get nodes → k3s node NotReady\n2. systemctl status k3s → stopped\n3. Fix: sudo systemctl start k3s\n4. kubectl get nodes → Ready",
}


def inject_node_down() -> None:
    subprocess.run(["sudo", "systemctl", "stop", "k3s"], timeout=30)


def cleanup_node_down() -> None:
    subprocess.run(["sudo", "systemctl", "start", "k3s"], timeout=60)


_image_pull_fail = {
    "symptoms": "Pod stuck in ImagePullBackOff; image not found in any registry.",
    "playbook": "1. kubectl get pods → ImagePullBackOff\n2. kubectl describe pod → Failed to pull image: repository not found\n3. Fix: kubectl set image deployment/<pod> <container>=<correct-image>\n4. kubectl rollout restart deployment/<pod>",
}


def inject_image_pull_fail() -> None:
    _run_kubectl_json(
        [
            "set",
            "image",
            "deployment/meeting-scribe-autoheal",
            "autoheal=nonexistent-image:latest",
        ],
        namespace=K3S_NAMESPACE,
    )


def cleanup_image_pull_fail() -> None:
    _run_kubectl_json(
        [
            "set",
            "image",
            "deployment/meeting-scribe-autoheal",
            "autoheal=willfarrell/autoheal:latest",
        ],
        namespace=K3S_NAMESPACE,
    )
