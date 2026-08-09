"""Pure (Click-free) helpers for the k8s command package.

``_render_manifest`` is re-exported from ``sddc.tools.k8s`` here so
command submodules and external callers (tests) can import it without
pulling in the Click command group.
"""

from sddc.tools.k8s import render_manifest as _render_manifest  # re-export

__all__ = ["_render_manifest"]
