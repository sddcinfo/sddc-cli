"""Container/Process-level demo scenarios.

Each scenario dict is named _<scenario-name> (e.g. _asr_oom).
Inject/cleanup functions follow the convention inject_<name> / cleanup_<name>.
The scenarios/__init__.py auto-discovers these by scanning module attributes.
"""

from __future__ import annotations

from sddc.commands.k3s._core import K3S_NAMESPACE, _run_kubectl_json

_asr_oom = {
    "symptoms": "ASR pod crash-looping with CUDA OOM error; translation falls back to cached results.",
    "playbook": "1. kubectl get pods → ASR in CrashLoopBackOff\n2. kubectl logs scribe-asr-<pod> --previous → CUDA out of memory\n3. Fix: kubectl set env deployment/meeting-scribe-vllm-asr SCRIBE_ASR_GPU_MEM_UTIL=0.10\n4. kubectl rollout status deployment/meeting-scribe-vllm-asr",
}


def inject_asr_oom() -> None:
    _run_kubectl_json(
        [
            "set",
            "env",
            "deployment/meeting-scribe-vllm-asr",
            "SCRIBE_ASR_GPU_MEM_UTIL=0.02",
        ],
        namespace=K3S_NAMESPACE,
    )


def cleanup_asr_oom() -> None:
    _run_kubectl_json(
        [
            "set",
            "env",
            "deployment/meeting-scribe-vllm-asr",
            "SCRIBE_ASR_GPU_MEM_UTIL=0.10",
        ],
        namespace=K3S_NAMESPACE,
    )


_tts_oom = {
    "symptoms": "TTS pod OOMKilled repeatedly; TTS health endpoint returns 503.",
    "playbook": "1. kubectl get pods → TTS in CrashLoopBackOff\n2. kubectl describe pod scribe-tts-<pod> → OOMKilled reason\n3. Fix: kubectl set resources deployment/meeting-scribe-tts --limits=memory=4Gi\n4. kubectl rollout status deployment/meeting-scribe-tts",
}


def inject_tts_oom() -> None:
    _run_kubectl_json(
        [
            "set",
            "resources",
            "deployment/meeting-scribe-tts",
            "--limits=memory=512Mi",
        ],
        namespace=K3S_NAMESPACE,
    )


def cleanup_tts_oom() -> None:
    _run_kubectl_json(
        [
            "set",
            "resources",
            "deployment/meeting-scribe-tts",
            "--limits=memory=4Gi",
        ],
        namespace=K3S_NAMESPACE,
    )


_diarize_stuck = {
    "symptoms": "Diarization pod healthcheck times out; autoheal restarts pod every few minutes.",
    "playbook": "1. kubectl get pods → diarize Running but not Ready\n2. kubectl describe pod → Liveness probe failed: timeout\n3. Fix: kubectl set env deployment/meeting-scribe-pyannote PYTORCH_CUDA_ALLOC_CONF=max_split_size_mb:512,expandable_segments:True\n4. kubectl rollout restart deployment/meeting-scribe-pyannote",
}


def inject_diarize_stuck() -> None:
    _run_kubectl_json(
        [
            "set",
            "env",
            "deployment/meeting-scribe-pyannote",
            "PYTORCH_CUDA_ALLOC_CONF=max_split_size_mb:512,expandable_segments:False",
        ],
        namespace=K3S_NAMESPACE,
    )


def cleanup_diarize_stuck() -> None:
    _run_kubectl_json(
        [
            "set",
            "env",
            "deployment/meeting-scribe-pyannote",
            "PYTORCH_CUDA_ALLOC_CONF=max_split_size_mb:512,expandable_segments:True",
        ],
        namespace=K3S_NAMESPACE,
    )


_tts_unhealthy = {
    "symptoms": "TTS /health endpoint returns 503; UI shows 'TTS stalled' badge.",
    "playbook": "1. kubectl exec into TTS pod → curl localhost:8002/health → 503\n2. Check TTS logs for errors\n3. Fix: restart TTS pod or fix the underlying issue",
}


def inject_tts_unhealthy() -> None:
    _run_kubectl_json(
        [
            "set",
            "env",
            "deployment/meeting-scribe-tts",
            "TTS_HEALTH_STATUS=degraded",
        ],
        namespace=K3S_NAMESPACE,
    )


def cleanup_tts_unhealthy() -> None:
    _run_kubectl_json(
        [
            "set",
            "env",
            "deployment/meeting-scribe-tts",
            "TTS_HEALTH_STATUS-",
        ],
        namespace=K3S_NAMESPACE,
    )


_asr_latency = {
    "symptoms": "ASR inference takes 30+ seconds per utterance; translation falls back to cache.",
    "playbook": "1. kubectl get pods → ASR Running\n2. kubectl logs → normal, no errors\n3. Check: kubectl describe pod → env SCRIBE_ASR_LATENCY_MS=30000\n4. Fix: kubectl set env deployment/meeting-scribe-vllm-asr SCRIBE_ASR_LATENCY_MS-\n5. kubectl rollout restart deployment/meeting-scribe-vllm-asr",
}


def inject_asr_latency() -> None:
    _run_kubectl_json(
        [
            "set",
            "env",
            "deployment/meeting-scribe-vllm-asr",
            "SCRIBE_ASR_LATENCY_MS=30000",
        ],
        namespace=K3S_NAMESPACE,
    )


def cleanup_asr_latency() -> None:
    _run_kubectl_json(
        [
            "set",
            "env",
            "deployment/meeting-scribe-vllm-asr",
            "SCRIBE_ASR_LATENCY_MS-",
        ],
        namespace=K3S_NAMESPACE,
    )
