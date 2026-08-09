"""Tests for PXE boot order via IPMI and integration into rescue boot / provision."""

import unittest
from unittest.mock import MagicMock, call, patch

# sddc.cli must import first: resolves a circular import.
import sddc.cli  # noqa: F401
from sddc.commands.rescue.boot_install import set_pxe_first_via_sum


class TestSetPxeFirstViaIpmi(unittest.TestCase):
    """Unit tests for set_pxe_first_via_sum() helper (IPMI raw command)."""

    @patch("sddc.tools.sum.raw_command")
    def test_success(self, mock_raw):
        mock_raw.side_effect = [
            (True, "00", ""),  # set command
            (True, "01 05 A0 04 00 00 00", ""),  # verify command
        ]
        ok, detail = set_pxe_first_via_sum("10.10.1.11", "admin", "pass")
        assert ok is True
        assert "One-time UEFI PXE" in detail
        assert mock_raw.call_count == 2

    @patch("sddc.tools.sum.raw_command")
    def test_set_fails(self, mock_raw):
        mock_raw.return_value = (False, "", "connection refused")
        ok, detail = set_pxe_first_via_sum("10.10.1.11", "admin", "pass")
        assert ok is False
        assert "failed" in detail.lower()

    @patch("sddc.tools.sum.raw_command")
    def test_verify_mismatch(self, mock_raw):
        mock_raw.side_effect = [
            (True, "00", ""),  # set succeeds
            (True, "01 05 00 00 00 00 00", ""),  # verify shows no override
        ]
        ok, detail = set_pxe_first_via_sum("10.10.1.11", "admin", "pass")
        assert ok is False
        assert "verify" in detail.lower()

    @patch("sddc.tools.sum.raw_command")
    def test_ipmi_command_bytes(self, mock_raw):
        """Verify the correct IPMI raw bytes are sent."""
        mock_raw.side_effect = [
            (True, "00", ""),
            (True, "01 05 A0 04 00 00 00", ""),
        ]
        set_pxe_first_via_sum("10.10.1.11", "admin", "pass")

        # First call: set boot params
        set_call = mock_raw.call_args_list[0]
        assert set_call[0][3] == "00 08 05 A0 04 00 00 00"

        # Second call: get boot params (verify)
        get_call = mock_raw.call_args_list[1]
        assert get_call[0][3] == "00 09 05 00 00"

    @patch("sddc.tools.sum.raw_command")
    def test_exception_handling(self, mock_raw):
        mock_raw.side_effect = RuntimeError("unexpected error")
        ok, detail = set_pxe_first_via_sum("10.10.1.11", "admin", "pass")
        assert ok is False


class TestRescueBootIpmiIntegration(unittest.TestCase):
    """Integration tests: rescue boot GRUB cleanup on IPMI failure."""

    @patch("sddc.commands.rescue.boot_install.set_pxe_first_via_sum", return_value=(False, "IPMI failed"))
    @patch("sddc.commands.rescue.boot_install.power_cycle_node")
    @patch("sddc.commands.rescue.boot_install.validate_ssh")
    @patch("sddc.grub.set_node_mode")
    def test_ipmi_failure_still_reverts_grub(self, mock_set_mode, mock_ssh, mock_power, mock_ipmi):
        """When IPMI fails inside rescue boot's try block,
        the finally block MUST still call set_node_mode(hostname, 'local')."""
        from click.testing import CliRunner

        from sddc.commands.rescue.boot_install import boot

        runner = CliRunner()
        _ = runner.invoke(boot, [], obj=self._make_nctx())

        # GRUB must be set to rescue then reverted to local
        set_mode_calls = mock_set_mode.call_args_list
        assert call("node1", "rescue") in set_mode_calls
        assert call("node1", "local") in set_mode_calls
        # Power cycle should NOT have been called (failed before it)
        mock_power.assert_not_called()

    @patch("sddc.commands.rescue.boot_install.set_pxe_first_via_sum", return_value=(True, "PXE override set"))
    @patch("sddc.commands.rescue.boot_install.power_cycle_node", return_value=(True, "ForceRestart issued"))
    @patch("sddc.commands.rescue.boot_install.validate_ssh", return_value=(True, "SSH accessible"))
    @patch("sddc.grub.set_node_mode")
    @patch("time.sleep")
    def test_ipmi_success_continues_to_power_cycle(self, mock_sleep, mock_set_mode, mock_ssh, mock_power, mock_ipmi):
        """When IPMI succeeds, power_cycle_node is called next."""
        from click.testing import CliRunner

        from sddc.commands.rescue.boot_install import boot

        runner = CliRunner()
        _ = runner.invoke(boot, [], obj=self._make_nctx())

        # Power cycle WAS called
        mock_power.assert_called_once()
        # GRUB cleanup in finally
        set_mode_calls = mock_set_mode.call_args_list
        assert call("node1", "local") in set_mode_calls

    def _make_nctx(self):
        """Create a minimal NodeContext for testing."""
        from sddc.cli import NodeContext

        node = MagicMock()
        node.hostname = "console-node1"
        node.os_hostname = "node1"
        node.os_ip = "10.10.1.21"
        node.console_ip = "10.10.1.11"

        nctx = NodeContext()
        nctx._nodes = [node]
        nctx._username = "admin"
        nctx._password = "pass"
        nctx.json_mode = False
        nctx.verbose = False
        return nctx


class TestProvisionIpmiIntegration(unittest.TestCase):
    """Integration tests: provision GRUB cleanup on IPMI failure."""

    @patch("sddc.commands.rescue.boot_install.set_pxe_first_via_sum", return_value=(False, "IPMI failed"))
    @patch("sddc.commands.rescue.boot_install.power_cycle_node")
    @patch("sddc.grub.set_node_mode")
    def test_provision_ipmi_failure_still_reverts_grub(self, mock_set_mode, mock_power, mock_ipmi):
        """When IPMI fails inside provision's inner try block,
        the inner finally MUST still call set_node_mode(hostname, 'local')."""
        from click.testing import CliRunner

        from sddc.cli import NodeContext
        from sddc.commands.incusos_iso import provision

        runner = CliRunner()
        node = MagicMock()
        node.hostname = "console-node1"
        node.os_hostname = "node1"
        node.os_ip = "10.10.1.21"
        node.console_ip = "10.10.1.11"
        node.boot_disk = "sda"

        nctx = NodeContext()
        nctx._nodes = [node]
        nctx._username = "admin"
        nctx._password = "pass"
        nctx.json_mode = False
        nctx.verbose = False

        with patch("os.path.exists", return_value=True):
            _ = runner.invoke(provision, [], obj=nctx)

        # GRUB must have been reverted to local (in finally block)
        set_mode_calls = mock_set_mode.call_args_list
        assert call("node1", "rescue") in set_mode_calls
        local_calls = [c for c in set_mode_calls if c == call("node1", "local")]
        assert len(local_calls) >= 1, f"Expected at least one set_node_mode('node1', 'local'), got: {set_mode_calls}"
        # Power cycle should NOT have been called
        mock_power.assert_not_called()


if __name__ == "__main__":
    unittest.main()
