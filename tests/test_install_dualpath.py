"""Tests for dual-path post-install (API vs rescue SSH) behavior."""

import json
import subprocess
import unittest
from unittest.mock import MagicMock, patch

# sddc.cli must import first: resolves a circular import.
import sddc.cli  # noqa: F401
from sddc.commands.incusos_iso import (
    _check_api_once,
    _check_rescue_ssh_once,
    _log_installed_version,
    _wait_for_api_or_rescue,
    _wait_for_node_down,
)


class TestCheckApiOnce(unittest.TestCase):
    """Test _check_api_once helper."""

    @patch("subprocess.run")
    def test_api_responds(self, mock_run):
        # Fixture must carry a `type` field - _check_api_once treats any
        # incus-osd structured response (sync or error) as "daemon alive".
        mock_run.return_value = MagicMock(returncode=0, stdout='{"type":"sync"}')
        assert _check_api_once("10.10.1.21") is True

    @patch("subprocess.run")
    def test_api_timeout(self, mock_run):
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="curl", timeout=8)
        assert _check_api_once("10.10.1.21") is False

    @patch("subprocess.run")
    def test_api_not_incusos(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="not json")
        assert _check_api_once("10.10.1.21") is False

    @patch("subprocess.run")
    def test_api_curl_fails(self, mock_run):
        mock_run.return_value = MagicMock(returncode=7, stdout="")
        assert _check_api_once("10.10.1.21") is False


class TestCheckRescueSshOnce(unittest.TestCase):
    """Test _check_rescue_ssh_once helper."""

    @patch("subprocess.run")
    def test_ssh_responds(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0)
        assert _check_rescue_ssh_once("10.10.1.21") is True

    @patch("subprocess.run")
    def test_ssh_timeout(self, mock_run):
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="ssh", timeout=8)
        assert _check_rescue_ssh_once("10.10.1.21") is False

    @patch("subprocess.run")
    def test_ssh_connection_refused(self, mock_run):
        mock_run.return_value = MagicMock(returncode=255)
        assert _check_rescue_ssh_once("10.10.1.21") is False


class TestWaitForNodeDown(unittest.TestCase):
    """Test _wait_for_node_down helper."""

    @patch("sddc.commands.incusos_iso._check_api_once", return_value=False)
    @patch("sddc.commands.incusos_iso._check_rescue_ssh_once", return_value=False)
    @patch("time.sleep")
    def test_node_already_down(self, mock_sleep, mock_ssh, mock_api):
        assert _wait_for_node_down("10.10.1.21", timeout=10) is True

    @patch("time.sleep")
    def test_node_goes_down_after_delay(self, mock_sleep):
        """SSH up initially, then goes down."""
        with patch("sddc.commands.incusos_iso._check_rescue_ssh_once", side_effect=[True, True, False]):
            with patch("sddc.commands.incusos_iso._check_api_once", return_value=False):
                assert _wait_for_node_down("10.10.1.21", timeout=30) is True

    @patch("sddc.commands.incusos_iso._check_api_once", return_value=True)
    @patch("sddc.commands.incusos_iso._check_rescue_ssh_once", return_value=True)
    @patch("time.sleep")
    def test_node_stays_up(self, mock_sleep, mock_ssh, mock_api):
        assert _wait_for_node_down("10.10.1.21", timeout=0) is False


class TestWaitForApiOrRescue(unittest.TestCase):
    """Test _wait_for_api_or_rescue dual-path poll.

    All tests mock _wait_for_node_down to skip the initial down-wait phase.
    """

    @patch("sddc.commands.incusos_iso._wait_for_node_down", return_value=True)
    @patch("sddc.commands.incusos_iso._check_rescue_ssh_once", return_value=False)
    @patch("sddc.commands.incusos_iso._check_api_once", return_value=True)
    @patch("time.sleep")
    def test_api_wins(self, mock_sleep, mock_api, mock_ssh, mock_down):
        assert _wait_for_api_or_rescue("10.10.1.21", timeout=30) == "api"

    @patch("sddc.commands.incusos_iso._wait_for_node_down", return_value=True)
    @patch("sddc.commands.incusos_iso._check_api_once", return_value=False)
    @patch("sddc.commands.incusos_iso._check_rescue_ssh_once", return_value=True)
    @patch("time.sleep")
    def test_rescue_wins(self, mock_sleep, mock_api, mock_ssh, mock_down):
        assert _wait_for_api_or_rescue("10.10.1.21", timeout=30) == "rescue"

    @patch("sddc.commands.incusos_iso._wait_for_node_down", return_value=True)
    @patch("sddc.commands.incusos_iso._check_rescue_ssh_once", return_value=False)
    @patch("sddc.commands.incusos_iso._check_api_once", return_value=False)
    @patch("time.sleep")
    def test_neither_responds(self, mock_sleep, mock_api, mock_ssh, mock_down):
        assert _wait_for_api_or_rescue("10.10.1.21", timeout=1) is None

    @patch("sddc.commands.incusos_iso._wait_for_node_down", return_value=True)
    @patch("time.sleep")
    def test_api_after_ssh_fail(self, mock_sleep, mock_down):
        """API responds on second iteration after SSH fails."""
        with patch("sddc.commands.incusos_iso._check_api_once", side_effect=[False, True]):
            with patch("sddc.commands.incusos_iso._check_rescue_ssh_once", return_value=False):
                assert _wait_for_api_or_rescue("10.10.1.21", timeout=60) == "api"

    @patch("sddc.commands.incusos_iso._wait_for_node_down", return_value=False)
    @patch("sddc.commands.incusos_iso._check_rescue_ssh_once", return_value=False)
    @patch("sddc.commands.incusos_iso._check_api_once", return_value=True)
    @patch("time.sleep")
    def test_proceeds_even_if_node_doesnt_go_down(self, mock_sleep, mock_api, mock_ssh, mock_down):
        """Still polls even if _wait_for_node_down times out."""
        assert _wait_for_api_or_rescue("10.10.1.21", timeout=30) == "api"


class TestLogInstalledVersion(unittest.TestCase):
    """Test _log_installed_version helper."""

    @patch("subprocess.run")
    def test_success(self, mock_run):
        """Valid /os/1.0 JSON returns version string."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps(
                {
                    "metadata": {
                        "environment": {
                            "os_version": "202602091609",
                            "os_name": "IncusOS",
                        }
                    }
                }
            ),
        )
        result = _log_installed_version("node1", "10.10.1.21")
        assert result == "202602091609"

    @patch("subprocess.run")
    def test_curl_fail(self, mock_run):
        """curl failure returns None (non-fatal)."""
        mock_run.return_value = MagicMock(returncode=7, stdout="")
        result = _log_installed_version("node1", "10.10.1.21")
        assert result is None

    @patch("subprocess.run")
    def test_bad_json(self, mock_run):
        """Invalid JSON returns None (non-fatal)."""
        mock_run.return_value = MagicMock(returncode=0, stdout="not json at all")
        result = _log_installed_version("node1", "10.10.1.21")
        assert result is None
