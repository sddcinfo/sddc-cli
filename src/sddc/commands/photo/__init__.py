"""``sddc photo`` - a thin front over the photo-forge still-photo engine.

The pass-through verbs (refine/ground/status/review/export) shell out to the
matching engine entry point; ``bakeoff`` and ``run`` also drive the imagegen GPU
mode so the engine has a live SwarmUI endpoint on the photo image flavor.

Split into a package (one module per verb) so no module nears the 1000-line
hard limit, matching the imagegen/comic house pattern."""

from __future__ import annotations

# Import the subcommand modules for the side effect of registering their
# @photo.command() subcommands on the group.
from . import authspec as _authspec  # noqa: F401
from . import bakeoff as _bakeoff  # noqa: F401
from . import export as _export  # noqa: F401
from . import ground as _ground  # noqa: F401
from . import refine as _refine  # noqa: F401
from . import review as _review  # noqa: F401
from . import run as _run  # noqa: F401
from . import status as _status  # noqa: F401
from ._group import photo

__all__ = ["photo"]
