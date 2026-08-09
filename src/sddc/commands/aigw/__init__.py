"""sddc aigw - LiteLLM AI gateway in front of the coding vLLM engine.

Operator-only observability proxy: every request from an external connector is
forwarded to the local vLLM engine and captured as a Langfuse trace. Kept out of
the customer install path (like ``imagegen``). See ``_core`` for how the
environment-specific Langfuse host/keys/CA are sourced from the state repo.
"""

from __future__ import annotations

# Import the subcommand modules for the side effect of registering their
# @aigw.command() subcommands on the group.
from . import down as _down  # noqa: F401
from . import status as _status  # noqa: F401
from . import up as _up  # noqa: F401
from ._group import aigw

__all__ = ["aigw"]
