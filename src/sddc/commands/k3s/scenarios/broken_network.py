"""Network-level demo scenarios.

Each scenario dict is named _<scenario-name>.
Inject/cleanup functions follow the convention inject_<name> / cleanup_<name>.
"""

from __future__ import annotations

from sddc.commands.k3s._core import K3S_NAMESPACE, K3S_RELEASE, _run_kubectl_json
from sddc.commands.k3s.registry import pinned_ip

_network_drop = {
    "symptoms": "meeting-scribe cannot reach diarization service; diarize logs show no incoming connections.",
    "playbook": "1. kubectl get networkpolicies → find blocking policy\n2. kubectl describe networkpolicy → check ingress/egress rules\n3. Fix: kubectl delete networkpolicy <name> -n meeting-scribe\n4. Verify: kubectl exec meeting-scribe-pod -- curl http://pyannote:8001/health",
}


def inject_network_drop() -> None:
    netpol = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": "drop-diarize-ingress", "namespace": K3S_NAMESPACE},
        "spec": {
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": "meeting-scribe-pyannote"}},
            "policyTypes": ["Ingress"],
            "ingress": [],
        },
    }
    _run_kubectl_json(["apply", "-f", "-"], namespace=K3S_NAMESPACE, input_data=netpol)


def cleanup_network_drop() -> None:
    _run_kubectl_json(
        [
            "delete",
            "networkpolicy",
            "drop-diarize-ingress",
            "-n",
            K3S_NAMESPACE,
            "--ignore-not-found",
        ]
    )


_dns_missing = {
    "symptoms": "TTS endpoint unreachable from main server; DNS resolution fails for meeting-scribe-tts.",
    "playbook": "1. kubectl get services -n meeting-scribe → TTS service missing\n2. kubectl describe service meeting-scribe-tts → not found\n3. Fix: helm upgrade --install meeting-scribe <chart> (recreates missing services)\n4. Verify: kubectl get services -n meeting-scribe",
}


def inject_dns_missing() -> None:
    _run_kubectl_json(
        [
            "delete",
            "service",
            f"{K3S_RELEASE}-tts",
            "-n",
            K3S_NAMESPACE,
            "--ignore-not-found",
        ]
    )


def cleanup_dns_missing() -> None:
    service = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": f"{K3S_RELEASE}-tts",
            "namespace": K3S_NAMESPACE,
            "labels": {"app.kubernetes.io/name": "meeting-scribe-tts", "app.kubernetes.io/instance": K3S_RELEASE},
        },
        "spec": {
            "type": "ClusterIP",
            # The re-apply MUST carry the registry pin: a bare ClusterIP Service
            # would get a dynamic address and break the static-pin invariant the
            # host app and `sddc k3s validate` rely on.
            "clusterIP": pinned_ip(K3S_NAMESPACE, f"{K3S_RELEASE}-tts"),
            "ports": [{"port": 8002, "targetPort": 8002, "protocol": "TCP"}],
            "selector": {"app.kubernetes.io/name": "meeting-scribe-tts", "app.kubernetes.io/instance": K3S_RELEASE},
        },
    }
    _run_kubectl_json(["apply", "-f", "-"], namespace=K3S_NAMESPACE, input_data=service)


_nodeport_bad = {
    "symptoms": "Main server returns 502 Bad Gateway on port 443; NodePort misconfigured.",
    "playbook": "1. kubectl get svc -n meeting-scribe → check NodePort value\n2. kubectl describe svc meeting-scribe → nodePort out of valid range\n3. Fix: kubectl edit svc meeting-scribe -n meeting-scribe → set nodePort to 30443\n4. Verify: curl -k https://<host>:30443/health",
}


def inject_nodeport_bad() -> None:
    _run_kubectl_json(
        [
            "patch",
            "service",
            f"{K3S_RELEASE}",
            "-n",
            K3S_NAMESPACE,
            "-p",
            '{"spec":{"ports":[{"nodePort":31000}]}}',
        ]
    )


def cleanup_nodeport_bad() -> None:
    _run_kubectl_json(
        [
            "patch",
            "service",
            f"{K3S_RELEASE}",
            "-n",
            K3S_NAMESPACE,
            "-p",
            '{"spec":{"ports":[{"nodePort":30443}]}}',
        ]
    )
