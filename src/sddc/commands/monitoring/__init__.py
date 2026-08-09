"""sddc monitoring - full-stack observability (HW → app, both clusters).

Codified, idempotent, `--cluster`-aware deployment of
kube-prometheus-stack + every SDDC-layer exporter + dashboards + rules
+ a single global Grafana with a Prometheus datasource per cluster.

Split into a package (one module per concern) so no file exceeds the
1000-line hard limit; submodules self-register on the group.
"""

from __future__ import annotations

# Importing the submodules registers their @monitoring.command(...)s.
from . import builtin as _builtin  # noqa: F401
from . import deploy_stack as _deploy_stack  # noqa: F401
from . import exporters as _exporters  # noqa: F401
from . import node_exporters as _node_exporters  # noqa: F401
from . import orchestrate as _orchestrate  # noqa: F401
from . import pki as _pki  # noqa: F401
from . import verify as _verify  # noqa: F401
from ._group import monitoring

__all__ = ["monitoring"]
