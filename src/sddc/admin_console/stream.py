"""Streaming helpers for the admin console.

Two modes:

* :func:`stream_readonly` runs a short read-only command and streams its output;
  a client disconnect cancels the child (safe, nothing is mutated). Ported from
  meeting-scribe ``routes/admin_provision.py`` (``__SDDC_EXIT__ {rc}`` sentinel).
* :func:`tail_job` follows a durable job's journal. A client disconnect stops the
  journal follower but does **not** kill the job (it is a separate transient
  unit). Final status comes from the job-status endpoint, not this stream.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

EXIT_SENTINEL = "__SDDC_EXIT__"
_TERM_GRACE_S = 10.0


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=_TERM_GRACE_S)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()


async def stream_readonly(argv: list[str]) -> AsyncIterator[str]:
    """Yield a read-only command's merged output, then a `__SDDC_EXIT__ rc` line.

    On client disconnect (the consumer stops iterating -> CancelledError), the
    child is terminated. Use only for read-only / idempotent commands; mutating
    work goes through the durable job runner instead.
    """
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        assert proc.stdout is not None
        async for raw in proc.stdout:
            yield raw.decode(errors="replace")
        rc = await proc.wait()
        yield f"{EXIT_SENTINEL} {rc}\n"
    except asyncio.CancelledError:
        await _terminate(proc)
        raise
    finally:
        await _terminate(proc)


async def tail_job(runner, job_id: str) -> AsyncIterator[str]:  # type: ignore[no-untyped-def]
    """Follow a durable job's journal. Disconnect stops the follower, NOT the job."""
    rec = runner.status(job_id)
    if rec is None:
        yield f"{EXIT_SENTINEL} unknown-job\n"
        return
    proc = await asyncio.create_subprocess_exec(
        "journalctl",
        "--user",
        "-u",
        rec.unit,
        "-f",
        "-n",
        "1000",
        "--no-pager",
        "-o",
        "cat",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        assert proc.stdout is not None
        async for raw in proc.stdout:
            yield raw.decode(errors="replace")
    except asyncio.CancelledError:
        # Stop following; the job's transient unit keeps running.
        await _terminate(proc)
        raise
    finally:
        await _terminate(proc)
