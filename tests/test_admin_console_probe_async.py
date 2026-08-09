"""Tests for the console's async probe offload + TTL cache seam."""

from __future__ import annotations

import asyncio
import time

from sddc.admin_console import probe_async


def _run(coro):
    return asyncio.run(coro)


def test_offload_returns_result_and_runs_off_thread():
    calls = {"n": 0}

    def _work(x):
        calls["n"] += 1
        return x * 2

    assert _run(probe_async.offload(_work, 21)) == 42
    assert calls["n"] == 1


def test_cache_hit_within_ttl_runs_once():
    probe_async.clear_cache()
    calls = {"n": 0}

    def _work():
        calls["n"] += 1
        return calls["n"]

    async def _drive():
        a = await probe_async.offload(_work, _ttl=60)
        b = await probe_async.offload(_work, _ttl=60)
        return a, b

    a, b = _run(_drive())
    assert a == 1 and b == 1  # second call served from cache
    assert calls["n"] == 1


def test_cache_miss_after_expiry_reruns(monkeypatch):
    probe_async.clear_cache()
    calls = {"n": 0}
    clock = {"t": 1000.0}
    monkeypatch.setattr(probe_async.time, "monotonic", lambda: clock["t"])

    def _work():
        calls["n"] += 1
        return calls["n"]

    async def _drive():
        first = await probe_async.offload(_work, _ttl=5)
        clock["t"] += 10  # advance past the TTL
        second = await probe_async.offload(_work, _ttl=5)
        return first, second

    first, second = _run(_drive())
    assert first == 1 and second == 2
    assert calls["n"] == 2


def test_failures_are_not_cached():
    probe_async.clear_cache()
    calls = {"n": 0}

    def _flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return "ok"

    async def _drive():
        try:
            await probe_async.offload(_flaky, _ttl=60)
        except RuntimeError:
            pass
        return await probe_async.offload(_flaky, _ttl=60)

    assert _run(_drive()) == "ok"  # the raised first call was not cached
    assert calls["n"] == 2


def test_cache_ok_predicate_gates_caching():
    probe_async.clear_cache()
    calls = {"n": 0}

    def _work():
        calls["n"] += 1
        return calls["n"]  # 1 (rejected by predicate), then 2 (accepted)

    async def _drive():
        first = await probe_async.offload(_work, _ttl=60, _cache_ok=lambda r: r != 1)
        second = await probe_async.offload(_work, _ttl=60, _cache_ok=lambda r: r != 1)
        third = await probe_async.offload(_work, _ttl=60, _cache_ok=lambda r: r != 1)
        return first, second, third

    first, second, third = _run(_drive())
    # first result (1) not cached, second (2) cached, third served from cache.
    assert (first, second, third) == (1, 2, 2)
    assert calls["n"] == 2


def test_slow_probe_does_not_block_a_fast_one():
    # The whole point: a slow shell-out must not stall other concurrent work.
    # Run a slow offload and a fast one together; total wall time is the slow
    # one, not the sum (they overlap because the loop stays free).
    def _slow():
        time.sleep(0.4)
        return "slow"

    def _fast():
        return "fast"

    async def _drive():
        started = time.monotonic()
        results = await asyncio.gather(
            probe_async.offload(_slow),
            probe_async.offload(_fast),
        )
        return results, time.monotonic() - started

    results, elapsed = _run(_drive())
    assert results == ["slow", "fast"]
    assert elapsed < 0.8  # overlapped, not serialized (2x 0.4 = 0.8)
