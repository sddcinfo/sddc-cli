"""Configuration-level demo scenarios.

Each scenario dict is named _<scenario-name>.
Inject/cleanup functions follow the convention inject_<name> / cleanup_<name>.
"""

from __future__ import annotations

from sddc.commands.k3s._core import K3S_NAMESPACE, _run_kubectl_json

_wrong_hf_cache = {
    "symptoms": "All model pods crash-loop with LocalEntryNotFoundError; models not loading.",
    "playbook": "1. kubectl get pods → all model pods in CrashLoopBackOff\n2. kubectl logs <pod> → LocalEntryNotFoundError: cannot find model at /tmp/fake-hf\n3. Fix: kubectl edit configmap meeting-scribe-env -n meeting-scribe → correct HF_HUB_CACHE path\n4. kubectl rollout restart deployment/<pod>",
}


def inject_wrong_hf_cache() -> None:
    for deploy in ["pyannote", "tts", "vllm-asr"]:
        _run_kubectl_json(
            [
                "set",
                "env",
                f"deployment/meeting-scribe-{deploy}",
                "HF_HUB_CACHE=/tmp/fake-hf",
            ],
            namespace=K3S_NAMESPACE,
        )


def cleanup_wrong_hf_cache() -> None:
    for deploy in ["pyannote", "tts", "vllm-asr"]:
        _run_kubectl_json(
            [
                "set",
                "env",
                f"deployment/meeting-scribe-{deploy}",
                "HF_HUB_CACHE=/data/huggingface",
            ],
            namespace=K3S_NAMESPACE,
        )


_no_gpu = {
    "symptoms": "GPU pods stuck in Pending state with 'Insufficient nvidia.com/gpu'.",
    "playbook": "1. kubectl get pods → GPU pods Pending\n2. kubectl describe pod → Events: Insufficient nvidia.com/gpu\n3. Fix: kubectl set resources deployment/<gpu-pod> --requests=nvidia.com/gpu=1\n4. Verify: pod transitions to Running",
}


def inject_no_gpu() -> None:
    _run_kubectl_json(
        [
            "set",
            "env",
            "deployment/meeting-scribe-vllm-asr",
            "GPU_REQUEST=0",
        ],
        namespace=K3S_NAMESPACE,
    )


def cleanup_no_gpu() -> None:
    _run_kubectl_json(
        [
            "set",
            "env",
            "deployment/meeting-scribe-vllm-asr",
            "GPU_REQUEST- ",
        ],
        namespace=K3S_NAMESPACE,
    )


_shm_zero = {
    "symptoms": "PyTorch CUDA errors from /dev/shm allocation failure; diarize and TTS crash.",
    "playbook": "1. kubectl describe pod → /dev/shm is 0 bytes\n2. kubectl logs → CUDA error: out of memory (shm allocation)\n3. Fix: kubectl edit deployment/<pod> → add emptyDir with medium: Memory, sizeLimit: 16Gi to /dev/shm\n4. kubectl rollout restart deployment/<pod>",
}


def inject_shm_zero() -> None:
    for deploy in ["pyannote", "tts", "vllm-asr"]:
        _run_kubectl_json(
            [
                "set",
                "env",
                f"deployment/meeting-scribe-{deploy}",
                "SHM_SIZE=0",
            ],
            namespace=K3S_NAMESPACE,
        )


def cleanup_shm_zero() -> None:
    for deploy in ["pyannote", "tts", "vllm-asr"]:
        _run_kubectl_json(
            [
                "set",
                "env",
                f"deployment/meeting-scribe-{deploy}",
                "SHM_SIZE- ",
            ],
            namespace=K3S_NAMESPACE,
        )


_mem_low = {
    "symptoms": "TTS pod OOMKilled within minutes of starting; memory limit too low for model.",
    "playbook": "1. kubectl get pods → TTS OOMKilled\n2. kubectl describe pod → Last State: OOMKilled, Exit Code: 137\n3. Fix: kubectl set resources deployment/meeting-scribe-tts --limits=memory=4Gi\n4. kubectl rollout status deployment/meeting-scribe-tts",
}


def inject_mem_low() -> None:
    _run_kubectl_json(
        [
            "set",
            "resources",
            "deployment/meeting-scribe-tts",
            "--limits=memory=512Mi",
        ],
        namespace=K3S_NAMESPACE,
    )


def cleanup_mem_low() -> None:
    _run_kubectl_json(
        [
            "set",
            "resources",
            "deployment/meeting-scribe-tts",
            "--limits=memory=4Gi",
        ],
        namespace=K3S_NAMESPACE,
    )
