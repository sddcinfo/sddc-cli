"""Shared plugin helpers - context unpacking, audit logging, error mapping.

Plugins under sddc.blueprint.plugins.* import from this module + the
sddc.tools.* surface. They MUST NOT import sddc.commands.* (CI gate).
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

from sddc.output import SddcError

AUDIT_LOG = Path(os.environ.get("SDDC_HOOK_AUDIT_LOG", str(Path.home() / ".sddc" / "hook-audit.log")))


class OperationError(SddcError):
    """Plugin operation failure with optional structured detail."""

    def __init__(self, message: str, *, code: str = "operation-failed", detail: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail or {}


def audit(ctx: dict, action: str, detail: dict | None = None) -> None:
    """Append a one-line JSON record to ~/.sddc/hook-audit.log.

    Logs survive plugin failures and are the post-mortem trail for
    `apply --resume` and the staged production cutover.
    """
    AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": time.time(),
        "deployment_id": ctx.get("deployment_id"),
        "node": ctx.get("node_name"),
        "node_type": ctx.get("node_type"),
        "action": action,
        "detail": detail or {},
    }
    import json

    with AUDIT_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")


def require_flag(ctx: dict, flag: str) -> None:
    """Raise OperationError if a `--confirm-*` flag is missing."""
    if not ctx.get(flag):
        raise OperationError(
            f"`{flag}` not set; this op alters live state and refuses to run without explicit confirmation.",
            code="requires-confirmation",
            detail={"flag": flag, "node": ctx.get("node_name")},
        )


def get_logger(name: str = "sddc.blueprint.plugin") -> logging.Logger:
    return logging.getLogger(name)


def prop(ctx: dict, key: str, default: Any = None) -> Any:
    """Convenience: pull a property from ctx['properties']."""
    return ctx.get("properties", {}).get(key, default)


def probe_already_done(ctx: dict, marker: str) -> bool:
    """Idempotency probe: a per-deployment marker file under
    ~/.sddc/blueprint-state/<id>/markers/<marker>. If present, the op
    has already completed.
    """
    sid = ctx.get("deployment_id")
    if not sid:
        return False
    p = Path.home() / ".sddc" / "blueprint-state" / sid / "markers" / marker
    return p.exists()


def mark_done(ctx: dict, marker: str) -> None:
    sid = ctx.get("deployment_id")
    if not sid:
        return
    p = Path.home() / ".sddc" / "blueprint-state" / sid / "markers" / marker
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(time.time()))
