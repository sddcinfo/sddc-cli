"""Tests for sddc.grub -- GRUB boot mode control."""

import textwrap
from unittest.mock import patch

import pytest

from sddc.grub import get_node_mode, set_all_local, set_node_mode

SAMPLE_GRUB_CFG = textwrap.dedent("""\
    set timeout=3
    serial --unit=0 --speed=115200
    set mode_node1=local
    set mode_node2=local
    set mode_node3=rescue
    set mode_node4=local
    menuentry "Ubuntu Rescue" {
        echo "test"
    }
    menuentry "Boot from local disk" {
        exit
    }
""")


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
        # Patch subprocess.run to write directly (no sudo needed in tests)
        original_run = __import__("subprocess").run

        def mock_tee(cmd, **kwargs):
            if cmd[:2] == ["sudo", "tee"] and len(cmd) == 3:
                path = cmd[2]
                content = kwargs.get("input", "")
                with open(path, "w") as f:
                    f.write(content)
                from unittest.mock import MagicMock

                result = MagicMock()
                result.returncode = 0
                result.stderr = ""
                return result
            return original_run(cmd, **kwargs)

        with patch("subprocess.run", side_effect=mock_tee):
            yield paths


def test_set_node_mode_changes_correct_node(grub_files):
    """Setting node1 to rescue only affects node1."""
    set_node_mode("node1", "rescue")
    with open(grub_files[0]) as f:
        content = f.read()
    assert "set mode_node1=rescue" in content


def test_set_node_mode_preserves_other_nodes(grub_files):
    """Setting node1 does not change node2, node3, node4."""
    set_node_mode("node1", "rescue")
    with open(grub_files[0]) as f:
        content = f.read()
    assert "set mode_node2=local" in content
    assert "set mode_node3=rescue" in content  # Was already rescue
    assert "set mode_node4=local" in content


def test_get_node_mode_returns_current_value(grub_files):
    """get_node_mode reads the current value from file."""
    assert get_node_mode("node1") == "local"
    assert get_node_mode("node3") == "rescue"


def test_set_all_local_resets_all(grub_files):
    """set_all_local resets all nodes to local."""
    set_node_mode("node1", "rescue")
    set_node_mode("node2", "rescue")
    set_all_local()
    with open(grub_files[0]) as f:
        content = f.read()
    assert "set mode_node1=local" in content
    assert "set mode_node2=local" in content
    assert "set mode_node3=local" in content  # Was rescue, now local
    assert "set mode_node4=local" in content


def test_set_node_mode_updates_both_files(grub_files):
    """Both HTTP and TFTP grub.cfg files are updated."""
    set_node_mode("node1", "rescue")
    for path in grub_files:
        with open(path) as f:
            assert "set mode_node1=rescue" in f.read()


def test_set_node_mode_invalid_mode(grub_files):
    """Invalid mode raises ValueError."""
    with pytest.raises(ValueError, match="Invalid mode"):
        set_node_mode("node1", "invalid")
