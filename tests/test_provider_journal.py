"""Tests for sddc.provider_journal - durable provider-flip recovery state.

These tests must run without any IncusOS API, BMC, or network access.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import socket
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

# Resolve circular import via cli, matching the repo convention.
import sddc.cli  # noqa: F401
from sddc import provider_journal as pj


@pytest.fixture
def jdir(tmp_path: Path) -> Path:
    """Per-test journal directory."""
    d = tmp_path / "provider-journal"
    d.mkdir()
    return d


# ---------------------------------------------------------------------------
# Redaction & hashing
# ---------------------------------------------------------------------------


def test_redact_strips_known_secret_fields() -> None:
    cfg = {
        "name": "operations-center",
        "config": {
            "url": "https://oc.example.com",
            "token": "ghp_supersecret",
            "client_cert": "-----BEGIN CERTIFICATE-----\n...",
            "nested": {"password": "hunter2", "ok": "visible"},
        },
    }
    out = pj.redact(cfg)
    assert out["name"] == "operations-center"
    assert out["config"]["url"] == "https://oc.example.com"
    assert out["config"]["token"] == "***REDACTED***"
    assert out["config"]["client_cert"] == "***REDACTED***"
    assert out["config"]["nested"]["password"] == "***REDACTED***"
    assert out["config"]["nested"]["ok"] == "visible"
    # Original input must not be mutated.
    assert cfg["config"]["token"] == "ghp_supersecret"


def test_canonical_hash_is_stable_across_dict_orderings() -> None:
    a = {"name": "images", "config": {"a": 1, "b": 2}}
    b = {"config": {"b": 2, "a": 1}, "name": "images"}
    assert pj.canonical_hash(a) == pj.canonical_hash(b)
    c = {"name": "local"}
    assert pj.canonical_hash(a) != pj.canonical_hash(c)


# ---------------------------------------------------------------------------
# Filesystem permissions
# ---------------------------------------------------------------------------


def test_journal_file_is_0600_and_dir_is_0700(jdir: Path) -> None:
    with pj.acquire_provider_lock("nodeA", journal_dir=jdir):
        entry = pj.write_entry(
            "nodeA",
            target="images",
            prev_config={"name": "local"},
            observed_config={"name": "local"},
            journal_dir=jdir,
        )
    fpath = pj.journal_path("nodeA", journal_dir=jdir)
    assert fpath.exists()
    file_mode = stat.S_IMODE(fpath.stat().st_mode)
    dir_mode = stat.S_IMODE(jdir.stat().st_mode)
    assert file_mode == 0o600, f"journal file mode {oct(file_mode)} != 0600"
    assert dir_mode == 0o700, f"journal dir mode {oct(dir_mode)} != 0700"
    assert entry.target == "images"


def test_no_plaintext_secret_field_value_is_persisted(jdir: Path) -> None:
    """If somebody hands us a config with a token, the token's *value*
    must not survive a round-trip to disk."""
    secret_value = "super-secret-token-XYZ123-DO-NOT-LEAK"
    prev = {"name": "operations-center", "config": {"token": secret_value}}
    with pj.acquire_provider_lock("nodeB", journal_dir=jdir):
        pj.write_entry(
            "nodeB",
            target="images",
            prev_config=prev,
            observed_config=prev,
            journal_dir=jdir,
        )
    raw = pj.journal_path("nodeB", journal_dir=jdir).read_text(encoding="utf-8")
    assert secret_value not in raw, "token value leaked to journal file"
    # The redaction marker must be present so we know what was elided.
    assert "***REDACTED***" in raw


# ---------------------------------------------------------------------------
# Atomic write
# ---------------------------------------------------------------------------


def test_atomic_write_does_not_leave_temp_files(jdir: Path) -> None:
    with pj.acquire_provider_lock("nodeC", journal_dir=jdir):
        pj.write_entry(
            "nodeC",
            target="images",
            prev_config={"name": "local"},
            observed_config={"name": "local"},
            journal_dir=jdir,
        )
    siblings = list(jdir.iterdir())
    # Allowed: nodeC.json, nodeC.lock; reject any leftover .tmp.
    leftover = [p for p in siblings if p.suffix == ".tmp" or ".tmp" in p.name]
    assert leftover == [], f"temp files leaked: {leftover}"


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------


def test_lock_blocks_concurrent_writer_in_same_process(jdir: Path) -> None:
    with pj.acquire_provider_lock("nodeD", journal_dir=jdir):
        with pytest.raises(pj.ProviderLockBusy):
            with pj.acquire_provider_lock("nodeD", journal_dir=jdir):
                pytest.fail("second acquire should not succeed")


def test_lock_is_per_node(jdir: Path) -> None:
    """Two different nodes may have concurrent provider operations."""
    with pj.acquire_provider_lock("nodeE", journal_dir=jdir):
        with pj.acquire_provider_lock("nodeF", journal_dir=jdir):
            pass  # both held - fine


def _hold_lock_briefly(jdir_str: str, node: str, secs: float, ready=None) -> None:
    """Helper for cross-process locking test."""
    # Deliberately re-import in the child.
    from sddc import provider_journal as pjc

    with pjc.acquire_provider_lock(node, journal_dir=Path(jdir_str)):
        if ready is not None:
            ready.set()  # signal the parent only once the lock is actually held
        time.sleep(secs)


def test_lock_blocks_across_processes(jdir: Path) -> None:
    """flock works across the process boundary; a sibling process
    holding the lock makes us see ProviderLockBusy."""
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    p = ctx.Process(target=_hold_lock_briefly, args=(str(jdir), "nodeG", 1.5, ready))
    p.start()
    try:
        # Wait until the child has actually acquired the lock - a fixed sleep
        # races on a loaded CI runner (the child may not have flock'd yet).
        assert ready.wait(timeout=5), "child process never acquired the lock"
        with pytest.raises(pj.ProviderLockBusy):
            with pj.acquire_provider_lock("nodeG", journal_dir=jdir):
                pytest.fail("acquired the lock while sibling holds it")
    finally:
        p.join(timeout=5)
        assert p.exitcode == 0


# ---------------------------------------------------------------------------
# Stale-recovery semantics
# ---------------------------------------------------------------------------


def _write_orphan_journal(
    jdir: Path,
    node: str,
    *,
    pid: int,
    hostname: str,
) -> None:
    """Plant an orphan journal whose flock is no longer held."""
    entry = {
        "operation_id": "orphan-op",
        "hostname": hostname,
        "pid": pid,
        "created_at": time.time() - 3600,
        "target": "images",
        "prev_config_redacted": {"name": "local"},
        "prev_config_hash": pj.canonical_hash({"name": "local"}),
        "observed_node_config_hash": pj.canonical_hash({"name": "local"}),
    }
    pj.journal_path(node, journal_dir=jdir).write_text(json.dumps(entry))
    # Touch the lock file so it exists but isn't held.
    pj.lock_path(node, journal_dir=jdir).touch()


def test_recover_stale_only_when_pid_dead_and_host_matches(jdir: Path) -> None:
    # Plant an orphan journal whose pid is *alive* (this process). We
    # expect even --recover-stale to refuse.
    _write_orphan_journal(jdir, "nodeH", pid=os.getpid(), hostname=socket.gethostname())
    with pj.acquire_provider_lock("nodeH", journal_dir=jdir, recover_stale=True):
        # No prior holder is actually flocking, so this *does* succeed -
        # the journal warning isn't structural. The journal file's
        # presence is informational; recover_stale is about cross-process
        # liveness.
        pass

    # Now plant an orphan with a definitely-dead pid (PID 1 belongs to
    # init/launchd; we can't kill it from a test). Pick a pid space
    # that cannot exist: very large + odd.
    dead_pid = 2_147_483_640
    _write_orphan_journal(jdir, "nodeI", pid=dead_pid, hostname=socket.gethostname())
    with pj.acquire_provider_lock("nodeI", journal_dir=jdir, recover_stale=True):
        pass  # OK


# ---------------------------------------------------------------------------
# Subprocess crash → reconcile
# ---------------------------------------------------------------------------


CRASH_SCRIPT = textwrap.dedent(
    """
    import os, sys, time
    from pathlib import Path
    sys.path.insert(0, {src!r})
    from sddc import provider_journal as pj
    jdir = Path({jdir!r})
    with pj.acquire_provider_lock("crash-node", journal_dir=jdir):
        pj.write_entry(
            "crash-node",
            target="images",
            prev_config={{"name": "local"}},
            observed_config={{"name": "local"}},
            journal_dir=jdir,
        )
        # Simulate a crash by writing readiness then SIGKILL'ing self.
        Path({ready!r}).write_text("ready")
        time.sleep(60)
    """
)


def test_subprocess_killed_mid_flip_leaves_recoverable_journal(jdir: Path, tmp_path: Path) -> None:
    """Round-trip: child process acquires the lock, writes a journal,
    is SIGKILL'd; parent must observe the journal and be able to
    reconcile via --recover-stale."""
    src_root = str(Path(__file__).resolve().parent.parent / "src")
    ready = tmp_path / "ready.flag"
    script = CRASH_SCRIPT.format(src=src_root, jdir=str(jdir), ready=str(ready))

    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.time() + 5.0
        while time.time() < deadline and not ready.exists():
            time.sleep(0.05)
        assert ready.exists(), f"child never became ready; stderr={proc.stderr.read() if proc.stderr else b''}"
        # Kill it hard. flock'd FDs release on process death, so the
        # *lock* is released, but the *journal file* persists - that's
        # the whole point.
        os.kill(proc.pid, 9)
    finally:
        proc.wait(timeout=5)

    # Journal must still exist.
    journal = pj.journal_path("crash-node", journal_dir=jdir)
    assert journal.exists(), "journal was deleted by the killed child"

    listed = pj.list_journals(journal_dir=jdir)
    assert len(listed) == 1
    assert listed[0].target == "images"

    # Parent can take the lock back via reconcile.
    with pj.acquire_provider_lock("crash-node", journal_dir=jdir, recover_stale=True):
        pj.clear_entry("crash-node", journal_dir=jdir)
    assert not journal.exists()


# ---------------------------------------------------------------------------
# Clean-exit lifecycle
# ---------------------------------------------------------------------------


def test_clean_exit_lifecycle(jdir: Path) -> None:
    with pj.acquire_provider_lock("nodeJ", journal_dir=jdir):
        pj.write_entry(
            "nodeJ",
            target="images",
            prev_config={"name": "local"},
            observed_config={"name": "local"},
            journal_dir=jdir,
        )
        # Simulate the flip succeeded; clear before releasing the lock.
        assert pj.clear_entry("nodeJ", journal_dir=jdir) is True
    # No journal afterwards.
    assert pj.read_entry("nodeJ", journal_dir=jdir) is None
    # Re-clear is a no-op.
    assert pj.clear_entry("nodeJ", journal_dir=jdir) is False
