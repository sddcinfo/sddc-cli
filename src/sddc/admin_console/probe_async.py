"""Async offload + short-TTL cache for the console's status probes.

Status-card handlers are ``async def`` (they share the single uvicorn event
loop), but the underlying reads shell out SYNCHRONOUSLY (``probes.run_text`` /
``cli_exec.run_json`` / raw ``subprocess.run``). Calling those directly on the
loop lets one slow shell-out (k3s topology, a GitHub API call, a network trace)
stall every other in-flight request, including static CSS/JS, so a dashboard
load fans out to a dozen cards and serializes behind the slowest one.

Route the blocking calls through here instead:

* :func:`offload` runs the blocking callable in a worker thread
  (``asyncio.to_thread``) so the event loop stays free while it waits.
* When ``ttl`` > 0 a successful result is cached for a few seconds, so rapid
  dashboard refreshes reuse a recent read rather than re-paying the shell-out.

The cache is read and written only on the event-loop thread (the ``await``
points are on the loop; only the ``fn`` call runs off-thread), so a plain dict
needs no lock.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

# cache key -> (expires_at_monotonic, value)
_cache: dict[Any, tuple[float, Any]] = {}


async def offload(
    fn: Callable[..., Any],
    *args: Any,
    _ttl: float = 0.0,
    _key: Any = None,
    _cache_ok: Callable[[Any], bool] | None = None,
    **kwargs: Any,
) -> Any:
    """Run blocking ``fn(*args, **kwargs)`` off the event loop, with optional TTL cache.

    ``_ttl`` seconds > 0 caches a result under ``_key`` (defaults to the callable
    name plus its args/kwargs). ``_cache_ok`` gates whether a given result is
    cacheable (e.g. only rc==0); exceptions are never cached. The underscore
    prefixes keep these control params from clashing with ``fn``'s own kwargs.
    """
    key = _key if _key is not None else (getattr(fn, "__qualname__", repr(fn)), args, tuple(sorted(kwargs.items())))
    if _ttl > 0:
        hit = _cache.get(key)
        if hit is not None and hit[0] > time.monotonic():
            return hit[1]
    result = await asyncio.to_thread(fn, *args, **kwargs)
    if _ttl > 0 and (_cache_ok is None or _cache_ok(result)):
        _cache[key] = (time.monotonic() + _ttl, result)
    return result


async def run_text(argv: list[str], *, ttl: float = 0.0, timeout: int | None = None) -> tuple[int, str, str]:
    """Offloaded :func:`sddc.admin_console.probes.run_text`. Only rc==0 is cached."""
    from sddc.admin_console import probes

    kw: dict[str, Any] = {} if timeout is None else {"timeout": timeout}
    return await offload(
        probes.run_text,
        argv,
        _ttl=ttl,
        _key=("run_text", tuple(argv)),
        _cache_ok=lambda r: r[0] == 0,
        **kw,
    )


async def run_json(argv: list[str], *, ttl: float = 0.0, timeout: int | None = None) -> dict:
    """Offloaded :func:`sddc.admin_console.cli_exec.run_json`.

    Raises ``CliError`` exactly like the sync helper (the exception propagates
    from the worker thread and is never cached)."""
    from sddc.admin_console.cli_exec import run_json as _run_json

    kw: dict[str, Any] = {} if timeout is None else {"timeout": timeout}
    return await offload(_run_json, argv, _ttl=ttl, _key=("run_json", tuple(argv)), **kw)


def clear_cache() -> None:
    """Drop all cached probe results (test seam)."""
    _cache.clear()
