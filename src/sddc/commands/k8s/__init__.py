"""Kubernetes application stack deployment commands.

This package replaces the former single ``k8s.py`` module (split for the
1000-line hard control). The Click group lives in ``_group`` and command
submodules self-register via ``@k8s.command(...)``; importing those
submodules here wires every command onto the group.

External callers keep the legacy import surface:

    from sddc.commands.k8s import k8s             # cli.py
    from sddc.commands.k8s import _render_manifest  # tests
    from sddc.commands.k8s import deploy_cni       # layering contract
"""

from ._core import _render_manifest
from ._group import k8s

# Importing the command submodules registers every @k8s.command(...) on
# the group. Order is irrelevant; each only depends on ._group / ._core.
from .deploy_agents import (
    deploy_agents_poc,
)
from .deploy_core import (
    deploy_argocd,
    deploy_cni,
    deploy_ingress,
    deploy_metallb,
)
from .deploy_infra import (
    deploy_cert_manager,
    deploy_istio,
    deploy_piraeus,
    deploy_registry,
)
from .ops import (
    kubectl,
    status,
    verify,
)

__all__ = [
    "k8s",
    "_render_manifest",
    "deploy_cni",
    "deploy_metallb",
    "deploy_argocd",
    "deploy_ingress",
    "deploy_cert_manager",
    "deploy_istio",
    "deploy_registry",
    "deploy_piraeus",
    "deploy_agents_poc",
    "kubectl",
    "status",
    "verify",
]
