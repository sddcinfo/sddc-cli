"""sddc k3s - single-node k3s cluster for meeting-scribe production deployment.

All logic is pure Python - no shell scripts. Every command is idempotent
and safe to re-run after a partial failure.

Public surface:
    sddc k3s preflight     - verify GB10 readiness
    sddc k3s install       - install k3s + NVIDIA plugin
    sddc k3s import-images - import container images into containerd
    sddc k3s deploy        - helm install/upgrade meeting-scribe and/or autosre
    sddc k3s enable        - cutover: health-gate the pinned backends + restart the app
    sddc k3s disable       - take the k8s backends offline (helm uninstall)
    sddc k3s status        - k8s cluster health summary
    sddc k3s demo          - deploy with injectable bugs
    sddc k3s bootstrap     - full sequence: preflight → install → import → deploy
    sddc k3s svc           - manage individual services (start/stop/restart/status/logs)
    sddc k3s mode          - switch the GB10's GPU mode (coder/dedicated/imagegen/splat)
    sddc k3s gpu-boot      - boot unit that asserts the default GPU mode (coder)
"""

from __future__ import annotations

# Command submodules - imported for their side-effect of registering
# @k3s.command() subcommands on the group.
from sddc.commands.k3s import (
    bootstrap,
    demo,
    deploy,
    gpu_boot,
    import_images,
    install,
    kubeconfig,
    mode,
    preflight,
    registry,
    scenarios,
    status,
    svc,
    topology,
    uninstall,
    validate,
)
from sddc.commands.k3s import (
    disable as _disable,
)
from sddc.commands.k3s import (
    enable as _enable,
)
from sddc.commands.k3s._core import (
    K3S_NAMESPACE,
    K3S_RELEASE,
    _autosre_helm_chart_path,
    _autosre_root,
    _check_command,
    _check_disk_space,
    _check_nvidia_driver,
    _fetch_oci_tar,
    _get_service_clusterip,
    _health_check_endpoint,
    _helm_install_chart,
    _helm_pyannote_enabled,
    _k3s_ctr_import,
    _k3s_ctr_pull,
    _k3s_kubeconfig,
    _run_step,
    _sddc_bin,
)
from sddc.commands.k3s._group import k3s

__all__ = [
    "K3S_NAMESPACE",
    "K3S_RELEASE",
    "_check_command",
    "_check_disk_space",
    "_check_nvidia_driver",
    "_autosre_helm_chart_path",
    "_autosre_root",
    "_fetch_oci_tar",
    "_get_service_clusterip",
    "_k3s_ctr_import",
    "_k3s_ctr_pull",
    "_health_check_endpoint",
    "_helm_install_chart",
    "_helm_pyannote_enabled",
    "_k3s_kubeconfig",
    "_run_step",
    "_sddc_bin",
    "demo",
    "deploy",
    "k3s",
    "preflight",
    "scenarios",
    "status",
    "validate",
    "bootstrap",
    "import_images",
    "install",
    "kubeconfig",
    "registry",
    "uninstall",
    "_disable",
    "_enable",
    "svc",
    "mode",
    "gpu_boot",
    "topology",
]
