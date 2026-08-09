"""Incus OS management commands: status, add-remote, verify, download-image, update, download-recovery-keys, mirror-apps.

This package replaces the former single ``incusos.py`` module. The
public import surface is unchanged: ``from sddc.commands.incusos import
incusos`` and the airgap helpers used by ``tests/test_airgap_stage.py``
keep working exactly as before.
"""

# Importing the command submodules registers their commands onto the
# ``incusos`` group via the @incusos.command() decorators. Each submodule
# imports the group from ._group itself, so import order here is
# irrelevant - there is no circular-import hazard.
from . import images, provider, status, verify  # noqa: F401
from ._core import (
    AIRGAP_REQUIRED_APPS,
    _link_or_copy,
    _stage_airgap_layout,
)
from ._group import incusos
from .images import verify_airgap_stage

__all__ = [
    "AIRGAP_REQUIRED_APPS",
    "_link_or_copy",
    "_stage_airgap_layout",
    "incusos",
    "verify_airgap_stage",
]
