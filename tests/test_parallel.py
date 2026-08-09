"""Tests for parallel multi-node execution in sddc-cli."""

import textwrap
import threading
import time
from dataclasses import dataclass
from unittest.mock import MagicMock, patch

import pytest

from sddc.grub import get_node_mode, set_node_mode

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

SAMPLE_GRUB_CFG = textwrap.dedent("""\
    set timeout=3
    serial --unit=0 --speed=115200
    set mode_node1=local
    set mode_node2=local
    set mode_node3=local
    set mode_node4=local
    menuentry "Ubuntu Rescue" {
        echo "test"
    }
""")


@dataclass
class FakeNode:
    hostname: str
    console_ip: str = "10.10.1.11"
    os_ip: str = "10.10.1.21"
    os_hostname: str = ""


@pytest.fixture
def grub_files(tmp_path):
    """Create temporary grub.cfg files and patch GRUB_CFG_FILES."""
    http_cfg = tmp_path / "http" / "grub.cfg"
    tftp_cfg = tmp_path / "tftp" / "grub.cfg"
    http_cfg.parent.mkdir(parents=True)
    tftp_cfg.parent.mkdir(parents=True)
    http_cfg.write_text(SAMPLE_GRUB_CFG)
    tftp_cfg.write_text(SAMPLE_GRUB_CFG)

    paths = [str(http_cfg), str(tftp_cfg)]
    with patch("sddc.grub.GRUB_CFG_FILES", paths):
        original_run = __import__("subprocess").run

        def mock_tee(cmd, **kwargs):
            if cmd[:2] == ["sudo", "tee"] and len(cmd) == 3:
                path = cmd[2]
                content = kwargs.get("input", "")
                with open(path, "w") as f:
                    f.write(content)
                result = MagicMock()
                result.returncode = 0
                result.stderr = ""
                return result
            return original_run(cmd, **kwargs)

        with patch("subprocess.run", side_effect=mock_tee):
            yield paths


# ---------------------------------------------------------------------------
# grub.py -- concurrent access tests
# ---------------------------------------------------------------------------


class TestGrubConcurrentAccess:
    """Verify that concurrent set_node_mode() calls for different nodes
    preserve all changes (no lost writes due to read-modify-write races)."""

    def test_concurrent_set_node_mode_preserves_all(self, grub_files):
        """Set all 4 nodes to rescue concurrently; verify all are set."""
        barrier = threading.Barrier(4)
        errors = []

        def set_rescue(hostname):
            try:
                barrier.wait(timeout=5)
                set_node_mode(hostname, "rescue")
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=set_rescue, args=(f"node{i}",)) for i in range(1, 5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        assert not errors, f"Threads raised errors: {errors}"

        with open(grub_files[0]) as f:
            content = f.read()

        for i in range(1, 5):
            assert f"set mode_node{i}=rescue" in content, f"node{i} was not set to rescue -- lost write detected"

    def test_concurrent_set_node_mode_updates_both_files(self, grub_files):
        """Concurrent calls update both HTTP and TFTP grub.cfg."""
        threads = [threading.Thread(target=set_node_mode, args=(f"node{i}", "rescue")) for i in range(1, 5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        for path in grub_files:
            with open(path) as f:
                content = f.read()
            for i in range(1, 5):
                assert f"set mode_node{i}=rescue" in content

    def test_interleaved_set_and_revert(self, grub_files):
        """Simulate rescue boot: set rescue then revert to local concurrently."""

        def set_and_revert(hostname):
            set_node_mode(hostname, "rescue")
            set_node_mode(hostname, "local")

        threads = [threading.Thread(target=set_and_revert, args=(f"node{i}",)) for i in range(1, 5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        for i in range(1, 5):
            assert get_node_mode(f"node{i}") == "local"


# ---------------------------------------------------------------------------
# run_on_nodes() -- parallel execution tests
# ---------------------------------------------------------------------------


class TestRunOnNodesParallel:
    """Test the parallelized run_on_nodes() function."""

    def _make_nctx(self, nodes):
        """Create a minimal NodeContext-like mock."""
        nctx = MagicMock()
        nctx.nodes = nodes
        nctx.json_mode = False
        nctx.verbose = False
        nctx.username = "admin"
        nctx.password = "pass"
        nctx.get_client.return_value = MagicMock()
        return nctx

    @patch("sddc.context.print_multi_node_results")
    def test_single_node_serial_fast_path(self, mock_print):
        """Single node does not use threading."""
        from sddc.cli import run_on_nodes

        node = FakeNode(hostname="console-node1")
        nctx = self._make_nctx([node])

        call_threads = []

        def op(client, node):
            call_threads.append(threading.current_thread())
            return {"status": "ok"}

        with patch("sys.exit"):
            results = run_on_nodes(nctx, op, label="test")

        assert len(results) == 1
        assert results[0]["node"] == "console-node1"
        assert results[0]["success"] is True
        assert call_threads[0] is threading.current_thread()

    @patch("sddc.context.print_multi_node_results")
    def test_multi_node_parallel_execution(self, mock_print):
        """Multiple nodes run in parallel (different threads)."""
        from sddc.cli import run_on_nodes

        nodes = [FakeNode(hostname=f"console-node{i}") for i in range(1, 5)]
        nctx = self._make_nctx(nodes)

        call_threads = {}
        barrier = threading.Barrier(4, timeout=10)

        def op(client, node):
            barrier.wait()  # All threads must reach here before any proceeds
            call_threads[node.hostname] = threading.current_thread()
            return {"status": "ok"}

        with patch("sys.exit"):
            results = run_on_nodes(nctx, op, label="test")

        assert len(results) == 4
        thread_ids = {t.ident for t in call_threads.values()}
        assert len(thread_ids) == 4, "Expected 4 distinct threads"

    @patch("sddc.context.print_multi_node_results")
    def test_results_sorted_to_original_node_order(self, mock_print):
        """Results are returned in original node order regardless of
        completion order."""
        from sddc.cli import run_on_nodes

        nodes = [FakeNode(hostname=f"console-node{i}") for i in range(1, 5)]
        nctx = self._make_nctx(nodes)

        # node4 finishes first, node1 finishes last
        delays = {"console-node1": 0.15, "console-node2": 0.10, "console-node3": 0.05, "console-node4": 0.0}

        def op(client, node):
            time.sleep(delays[node.hostname])
            return {"status": "ok"}

        with patch("sys.exit"):
            results = run_on_nodes(nctx, op, label="test")

        result_order = [r["node"] for r in results]
        assert result_order == ["console-node1", "console-node2", "console-node3", "console-node4"]

    @patch("sddc.context.print_multi_node_results")
    def test_mixed_success_and_failure_isolation(self, mock_print):
        """One node failing does not affect other nodes' results."""
        import click.exceptions

        from sddc.cli import run_on_nodes

        nodes = [FakeNode(hostname=f"console-node{i}") for i in range(1, 4)]
        nctx = self._make_nctx(nodes)

        def op(client, node):
            if node.hostname == "console-node2":
                raise Exception("BMC timeout")
            return {"status": "ok"}

        try:
            results = run_on_nodes(nctx, op, label="test")
        except click.exceptions.Exit:
            results = mock_print.call_args[0][0] if mock_print.call_args else []

        assert results[0]["success"] is True
        assert results[1]["success"] is False
        assert "BMC timeout" in results[1]["error"]
        assert results[2]["success"] is True


# ---------------------------------------------------------------------------
# run_on_nodes_ssh() -- parallel execution tests
# ---------------------------------------------------------------------------


class TestRunOnNodesSshParallel:
    """Test the parallelized run_on_nodes_ssh() function."""

    def _make_nctx(self, nodes):
        nctx = MagicMock()
        nctx.nodes = nodes
        nctx.json_mode = False
        nctx.verbose = False
        return nctx

    @patch("sddc.context.print_multi_node_results")
    def test_single_node_serial_fast_path(self, mock_print):
        """Single node uses serial path."""
        from sddc.cli import run_on_nodes_ssh

        node = FakeNode(hostname="console-node1")
        nctx = self._make_nctx([node])

        def op(node):
            return {"node": node.hostname, "success": True, "data": {"output": "ok"}}

        with patch("sys.exit"):
            results = run_on_nodes_ssh(nctx, op, label="test")

        assert len(results) == 1
        assert results[0]["success"] is True

    @patch("sddc.context.print_multi_node_results")
    def test_multi_node_parallel_execution(self, mock_print):
        """Multiple nodes run in parallel."""
        from sddc.cli import run_on_nodes_ssh

        nodes = [FakeNode(hostname=f"console-node{i}") for i in range(1, 5)]
        nctx = self._make_nctx(nodes)

        call_threads = {}
        barrier = threading.Barrier(4, timeout=10)

        def op(node):
            barrier.wait()
            call_threads[node.hostname] = threading.current_thread()
            return {"node": node.hostname, "success": True, "data": {"output": "ok"}}

        with patch("sys.exit"):
            results = run_on_nodes_ssh(nctx, op, label="test")

        assert len(results) == 4
        thread_ids = {t.ident for t in call_threads.values()}
        assert len(thread_ids) == 4

    @patch("sddc.context.print_multi_node_results")
    def test_results_sorted_to_original_node_order(self, mock_print):
        """Results are sorted to original node order."""
        from sddc.cli import run_on_nodes_ssh

        nodes = [FakeNode(hostname=f"console-node{i}") for i in range(1, 5)]
        nctx = self._make_nctx(nodes)

        delays = {"console-node1": 0.15, "console-node2": 0.10, "console-node3": 0.05, "console-node4": 0.0}

        def op(node):
            time.sleep(delays[node.hostname])
            return {"node": node.hostname, "success": True, "data": {"output": "ok"}}

        with patch("sys.exit"):
            results = run_on_nodes_ssh(nctx, op, label="test")

        result_order = [r["node"] for r in results]
        assert result_order == ["console-node1", "console-node2", "console-node3", "console-node4"]

    @patch("sddc.context.print_multi_node_results")
    def test_mixed_success_and_failure_isolation(self, mock_print):
        """Per-node error isolation -- one failure doesn't affect others."""
        import click.exceptions

        from sddc.cli import run_on_nodes_ssh

        nodes = [FakeNode(hostname=f"console-node{i}") for i in range(1, 4)]
        nctx = self._make_nctx(nodes)

        def op(node):
            if node.hostname == "console-node2":
                return {"node": node.hostname, "success": False, "error": "SSH timeout"}
            return {"node": node.hostname, "success": True, "data": {"output": "ok"}}

        try:
            results = run_on_nodes_ssh(nctx, op, label="test")
        except click.exceptions.Exit:
            results = mock_print.call_args[0][0] if mock_print.call_args else []

        assert results[0]["success"] is True
        assert results[1]["success"] is False
        assert "SSH timeout" in results[1]["error"]
        assert results[2]["success"] is True
