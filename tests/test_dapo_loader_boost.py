"""Hermetic tests for the EO image-loader cgroup-boost snippet.

No network, no runner. These pin the regression that caused the
6 h / 32-of-126 install: the original watcher used a fixed
``for i in $(seq 1 600)`` (20-min) window that expired ~18 min BEFORE
the loader container was even created (the pre-loader 20 GB
``docker load`` runs ~38 min), and it ``break``-ed after the first
boost so the installer's RETRY recreation reverted it to 2 CPU / 2 GiB.
"""

from __future__ import annotations

import sddc.cli  # noqa: F401  (resolves command registration, repo convention)
from sddc.commands.dapo import _loader_boost_snippet


def test_default_snippet_targets_8cpu_12gib() -> None:
    s = _loader_boost_snippet()
    assert "eo-images-loader" in s
    assert "docker update --cpus 8 --memory 12g --memory-swap 12g eo-images-loader" in s
    # NanoCpus target guard = cpus * 1e9 (8 CPU).
    assert "8000000000" in s


def test_snippet_uses_wall_clock_not_fixed_iteration_window() -> None:
    """Regression: must poll on a real clock for the FULL install window,
    not a fixed 20-min ``seq 1 600`` budget that expires before the
    pre-loader docker-load even finishes."""
    s = _loader_boost_snippet()
    assert "seq 1 600" not in s
    assert "date +%s" in s
    # Default window must cover pre-loader load + 2400 s cap + retries.
    assert "+ 14400" in s


def test_snippet_reapplies_on_retry_recreation() -> None:
    """Regression: must NOT ``break`` after the first boost - RETRY_ON_
    FAILURE destroys+recreates the loader at the default limits, so the
    watcher has to keep re-applying for the whole window."""
    s = _loader_boost_snippet()
    assert "break" not in s
    assert "while [ $(date +%s) -lt $end ]" in s


def test_background_flag_controls_trailing_ampersand() -> None:
    bg = _loader_boost_snippet(background=True)
    fg = _loader_boost_snippet(background=False)
    assert bg.rstrip().endswith("&")
    assert not fg.rstrip().endswith("&")
    # Only difference is the trailing backgrounding operator.
    assert bg.rstrip()[:-1].rstrip() == fg.rstrip()


def test_custom_cpus_and_memory_propagate() -> None:
    s = _loader_boost_snippet(cpus=4, mem_gib=6, max_secs=900, interval=5)
    assert "docker update --cpus 4 --memory 6g --memory-swap 6g eo-images-loader" in s
    assert "4000000000" in s  # 4 * 1e9 NanoCpus target
    assert "+ 900" in s
    assert "sleep 5" in s
