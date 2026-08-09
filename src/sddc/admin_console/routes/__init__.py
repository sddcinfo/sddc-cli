"""Control-card route modules for the GB10 admin console.

Each module exposes ``register(app, auth, runner)`` which adds its routes to the
FastAPI app, gated via ``Depends(auth.require)`` for anything beyond read-only
status. The app factory (:mod:`sddc.admin_console.app`) calls each in turn.
"""

from __future__ import annotations
