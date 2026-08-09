"""Sibling-repo + Helm-chart discovery for the k3s commands.

Split out of ``_core`` to keep that module under the 1000-line hard limit. Every
resolver prefers the appliance ``/data/repos/<name>`` layout (overridable via
``MEETING_SCRIBE_REPO_ROOT``) before the legacy onboard / monorepo / ``/opt``
candidates, so a venv-only ``sddc`` on a freshly-onboarded GB10 still finds the
meetingscribe / autosre / autoswe charts. Path math is identical to ``_core``
because this file lives in the same package directory.
"""

from __future__ import annotations

import os
from pathlib import Path

# Helm chart location (relative to meeting-scribe repo root). Resolved lazily.
_K3S_HELM_CHART: Path | None = None


def _repos_base() -> Path:
    """Base dir the appliance bootstrap clones sibling repos into.

    The GB10 install lays the public repos out under ``/data/repos/<name>``
    (overridable via ``MEETING_SCRIBE_REPO_ROOT``, the same contract the
    meetingscribe bootstrap honors). This is the highest-priority candidate for
    every sibling-repo resolver below so a venv-only ``sddc`` on the appliance
    finds the meetingscribe/autosre/autoswe charts.
    """
    return Path(os.environ.get("MEETING_SCRIBE_REPO_ROOT", "/data/repos")).expanduser()


def _meeting_scribe_root() -> Path:
    """Resolve the meetingscribe repo root.

    On a freshly-onboarded GB10, `gb10 onboard` clones to ~/meetingscribe and
    the sddc CLI is installed under /opt/sddc-cli, so the package walk-up never
    reaches the repo - ~/meetingscribe MUST be a first-class candidate.
    """
    # Highest priority: the appliance /data/repos layout, then the canonical
    # onboard clone path, then the dev monorepo checkout, then a shared /opt install.
    explicit = [
        _repos_base() / "meetingscribe",
        Path.home() / "meetingscribe",
        Path.home() / "sddcinfo" / "repos" / "meetingscribe",
        Path("/opt/meetingscribe"),
    ]
    for c in explicit:
        if (c / "pyproject.toml").exists():
            return c
    # Try relative to this file's package (dev/editable monorepo layout).
    candidate = Path(__file__).resolve()
    for parent in candidate.parents:
        if (
            (parent / "docker-compose.gb10.yml").exists()
            or (parent / "pyproject.toml").exists()
            and (parent / "helm" / "meeting-scribe").exists()
        ):
            return parent
    for rel in (
        "../../../../../repos/meetingscribe",
        "../../../repos/meetingscribe",
    ):
        candidate = Path(__file__).resolve().parent / rel
        if (candidate / "pyproject.toml").exists():
            return candidate.resolve()
    # Default: assume we're in the monorepo root.
    return Path.cwd() / "repos" / "meetingscribe"


def _helm_chart_path() -> Path:
    """Return the path to the helm/meeting-scribe/ directory."""
    global _K3S_HELM_CHART
    if _K3S_HELM_CHART is None:
        _K3S_HELM_CHART = _meeting_scribe_root() / "helm" / "meeting-scribe"
    return _K3S_HELM_CHART


def _autosre_root() -> Path:
    """Return the autosre repo root (/data/repos/autosre, ~/autosre, or monorepo)."""
    # The appliance public slug is `autosre`; the legacy monorepo dir is `auto-sre`.
    candidates = [
        _repos_base() / "autosre",
        Path.home() / "autosre",
        Path(__file__).resolve().parents[6] / "repos" / "auto-sre",
        Path.cwd() / "repos" / "auto-sre",
    ]
    for c in candidates:
        if (c / "helm" / "autosre").exists():
            return c
    return Path.home() / "autosre"


def _autosre_helm_chart_path() -> Path:
    """Return the path to the helm/autosre/ directory."""
    return _autosre_root() / "helm" / "autosre"


def _autoswe_root() -> Path:
    """Return the autoswe repo root (/data/repos/autoswe, ~/autoswe, or monorepo)."""
    candidates = [
        _repos_base() / "autoswe",
        Path.home() / "autoswe",
        Path(__file__).resolve().parents[6] / "repos" / "autoswe",
        Path.cwd() / "repos" / "autoswe",
    ]
    for c in candidates:
        if (c / "helm" / "autoswe").exists():
            return c
    return Path.home() / "autoswe"


def _autoswe_helm_chart_path() -> Path:
    """Return the path to the helm/autoswe/ directory."""
    return _autoswe_root() / "helm" / "autoswe"


def _aidp_root() -> Path:
    """Return the aidp repo root (/data/repos/aidp, ~/aidp, or monorepo)."""
    candidates = [
        _repos_base() / "aidp",
        Path.home() / "aidp",
        Path.home() / "sddcinfo" / "repos" / "aidp",
        Path(__file__).resolve().parents[6] / "repos" / "aidp",
        Path.cwd() / "repos" / "aidp",
    ]
    for c in candidates:
        if (c / "helm" / "aidp").exists():
            return c
    return Path.home() / "aidp"


def _aidp_helm_chart_path() -> Path:
    """Return the path to the helm/aidp/ directory."""
    return _aidp_root() / "helm" / "aidp"


def _splatfarm_root() -> Path:
    """Return the splatfarm repo root (/data/repos/splatfarm, ~/splatfarm, the
    sddcinfo monorepo checkout, or repos/splatfarm). splatfarm is the self-
    contained k3s-pod splat pipeline (GB10 / amd-gaming / cloud)."""
    candidates = [
        _repos_base() / "splatfarm",
        Path.home() / "splatfarm",
        Path.home() / "sddcinfo" / "repos" / "splatfarm",
        Path(__file__).resolve().parents[6] / "repos" / "splatfarm",
        Path.cwd() / "repos" / "splatfarm",
    ]
    for c in candidates:
        if (c / "helm" / "splatfarm").exists():
            return c
    return Path.home() / "splatfarm"


def _splatfarm_helm_chart_path() -> Path:
    """Return the path to the helm/splatfarm/ directory."""
    return _splatfarm_root() / "helm" / "splatfarm"


def _repo_wiki_helm_chart_path() -> Path:
    """Return the path to the repo-wiki Helm chart.

    Unlike the app stacks, this chart is bundled in sddc-cli itself (like
    ``blueprints/``), so the resolver prefers the appliance/dev sddc-cli checkout
    and falls back to the chart shipped beside this package."""
    candidates = [
        _repos_base() / "sddc-cli" / "helm" / "repo-wiki",
        Path.home() / "sddcinfo" / "repos" / "sddc-cli" / "helm" / "repo-wiki",
        Path(__file__).resolve().parents[4] / "helm" / "repo-wiki",
    ]
    for c in candidates:
        if (c / "Chart.yaml").exists():
            return c
    return candidates[-1]


def _imagegen_helm_chart_path() -> Path:
    """Return the path to the imagegen Helm chart (SwarmUI/ComfyUI image gen).

    Bundled in sddc-cli itself like repo-wiki, so the resolver prefers the
    appliance/dev sddc-cli checkout and falls back to the chart shipped beside
    this package."""
    candidates = [
        _repos_base() / "sddc-cli" / "helm" / "imagegen",
        Path.home() / "sddcinfo" / "repos" / "sddc-cli" / "helm" / "imagegen",
        Path(__file__).resolve().parents[4] / "helm" / "imagegen",
    ]
    for c in candidates:
        if (c / "Chart.yaml").exists():
            return c
    return candidates[-1]
