"""sddc imagegen - SwarmUI/ComfyUI image-generation pipeline on the GB10.

Runs SwarmUI GPU-exclusively in a dedicated k3s mode: `up` vacates the GPU by
scaling meeting-scribe + the coding vLLM to 0 (via autosre's durable latch,
extended to a third `imagegen` mode) and starts SwarmUI; `down` reverses it.

`up`/`down` are idempotent RECONCILERS over live truth (autosre latch + the
imagegen Deployment replicas + pod readiness), so a crash-interrupted switch is
repaired on the next invocation rather than stranding the box with both vLLM and
SwarmUI down (or fighting for the single GB10 GPU).

Split into a package (one file per subcommand) so no module exceeds the
1000-line hard limit.
"""

from __future__ import annotations

# Import the subcommand modules for the side effect of registering their
# @imagegen.command()/@models.command() subcommands on the group(s).
from . import down as _down  # noqa: F401
from . import models as _models  # noqa: F401
from . import status as _status  # noqa: F401
from . import up as _up  # noqa: F401
from ._group import imagegen

__all__ = ["imagegen"]
