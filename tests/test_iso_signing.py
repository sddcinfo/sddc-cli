"""Tests for verify-iso-signing command."""

import unittest
from unittest.mock import MagicMock, patch

# sddc.cli must import first: resolves a circular import.
import sddc.cli  # noqa: F401


class TestVerifyIsoSigning(unittest.TestCase):
    """Unit tests for the verify-iso-signing command."""

    def _invoke(self, args=None, base_image="/fake/test.iso"):
        from click.testing import CliRunner

        from sddc.commands.incusos_iso import verify_iso_signing

        runner = CliRunner()
        cli_args = ["--base-image", base_image] if base_image else []
        if args:
            cli_args.extend(args)
        return runner.invoke(verify_iso_signing, cli_args)

    def test_missing_iso(self):
        """Error when ISO file does not exist."""
        with patch("os.path.exists", side_effect=lambda p: "incusos-db-2026.der" in str(p)):
            result = self._invoke(base_image="/nonexistent/test.iso")
        assert result.exit_code != 0
        assert "ISO not found" in result.output or "not found" in (result.output + str(result.exception or ""))

    @patch("sddc.iso_utils.parse_iso_gpt")
    @patch("os.path.exists", return_value=True)
    @patch("os.path.getsize", return_value=1024)
    def test_no_esp_partition(self, mock_size, mock_exists, mock_parse):
        """Error when ISO has no ESP partition."""
        mock_parse.return_value = [
            {"number": 1, "is_esp": False, "name": "rootfs", "start_byte": 0, "size_bytes": 1024}
        ]
        result = self._invoke()
        assert result.exit_code != 0
        assert "No EFI System Partition" in result.output

    @patch("subprocess.run")
    @patch("sddc.iso_utils.parse_iso_gpt")
    @patch("os.path.exists", return_value=True)
    @patch("os.path.getsize", return_value=4096)
    def test_pass_with_valid_signature(self, mock_size, mock_exists, mock_parse, mock_run):
        """PASS when sbverify --cert returns 0."""
        mock_parse.return_value = [{"number": 1, "is_esp": True, "name": "esp", "start_byte": 0, "size_bytes": 2048}]

        def run_side_effect(cmd, **kwargs):
            if isinstance(cmd, list) and "mcopy" in cmd:
                out_path = cmd[-1]
                with open(out_path, "wb") as f:
                    f.write(b"\x00" * 64)
                return MagicMock(returncode=0, stdout="", stderr="")
            elif isinstance(cmd, list) and "sbverify" in cmd:
                if "--cert" in cmd:
                    return MagicMock(returncode=0, stdout="Signature verified OK", stderr="")
                elif "--list" in cmd:
                    return MagicMock(returncode=0, stdout="signature 1\nimage signature isance: IncusOS", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        mock_run.side_effect = run_side_effect

        # We need to mock file reads for the ESP extraction
        import builtins

        original_open = builtins.open

        def mock_open_factory(path, *args, **kwargs):
            mode = args[0] if args else kwargs.get("mode", "r")
            if "/fake/test.iso" in str(path) and "b" in str(mode):
                m = MagicMock()
                m.__enter__ = lambda s: s
                m.__exit__ = MagicMock(return_value=False)
                m.seek = MagicMock()
                m.read = MagicMock(return_value=b"\x00" * 2048)
                return m
            return original_open(path, *args, **kwargs)

        with patch("builtins.open", side_effect=mock_open_factory):
            result = self._invoke()

        assert result.exit_code == 0
        assert "PASS" in result.output

    @patch("subprocess.run")
    @patch("sddc.iso_utils.parse_iso_gpt")
    @patch("os.path.exists", return_value=True)
    @patch("os.path.getsize", return_value=4096)
    def test_fail_with_invalid_signature(self, mock_size, mock_exists, mock_parse, mock_run):
        """FAIL when sbverify --cert returns non-zero."""
        mock_parse.return_value = [{"number": 1, "is_esp": True, "name": "esp", "start_byte": 0, "size_bytes": 2048}]

        def run_side_effect(cmd, **kwargs):
            if isinstance(cmd, list) and "mcopy" in cmd:
                out_path = cmd[-1]
                with open(out_path, "wb") as f:
                    f.write(b"\x00" * 64)
                return MagicMock(returncode=0, stdout="", stderr="")
            elif isinstance(cmd, list) and "sbverify" in cmd:
                if "--cert" in cmd:
                    return MagicMock(returncode=1, stdout="", stderr="Signature verification failed")
                elif "--list" in cmd:
                    return MagicMock(returncode=0, stdout="signature 1", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        mock_run.side_effect = run_side_effect

        import builtins

        original_open = builtins.open

        def mock_open_factory(path, *args, **kwargs):
            mode = args[0] if args else kwargs.get("mode", "r")
            if "/fake/test.iso" in str(path) and "b" in str(mode):
                m = MagicMock()
                m.__enter__ = lambda s: s
                m.__exit__ = MagicMock(return_value=False)
                m.seek = MagicMock()
                m.read = MagicMock(return_value=b"\x00" * 2048)
                return m
            return original_open(path, *args, **kwargs)

        with patch("builtins.open", side_effect=mock_open_factory):
            result = self._invoke()

        assert result.exit_code != 0
        assert "NOT signed" in result.output

    @patch("subprocess.run")
    @patch("sddc.iso_utils.parse_iso_gpt")
    @patch("os.path.exists", return_value=True)
    @patch("os.path.getsize", return_value=4096)
    def test_mcopy_not_found(self, mock_size, mock_exists, mock_parse, mock_run):
        """Error message when mcopy is not installed."""
        mock_parse.return_value = [{"number": 1, "is_esp": True, "name": "esp", "start_byte": 0, "size_bytes": 2048}]

        def run_side_effect(cmd, **kwargs):
            if isinstance(cmd, list) and "openssl" in cmd:
                # openssl DER->PEM conversion succeeds
                out_path = cmd[-1]  # -out <path>
                with open(out_path, "w") as f:
                    f.write("-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n")
                return MagicMock(returncode=0, stdout="", stderr="")
            elif isinstance(cmd, list) and "mcopy" in cmd:
                raise FileNotFoundError("mcopy")
            return MagicMock(returncode=0, stdout="", stderr="")

        mock_run.side_effect = run_side_effect

        import builtins

        original_open = builtins.open

        def mock_open_factory(path, *args, **kwargs):
            mode = args[0] if args else kwargs.get("mode", "r")
            if "/fake/test.iso" in str(path) and "b" in str(mode):
                m = MagicMock()
                m.__enter__ = lambda s: s
                m.__exit__ = MagicMock(return_value=False)
                m.seek = MagicMock()
                m.read = MagicMock(return_value=b"\x00" * 2048)
                return m
            return original_open(path, *args, **kwargs)

        with patch("builtins.open", side_effect=mock_open_factory):
            result = self._invoke()

        assert result.exit_code != 0
        assert "mtools" in result.output


if __name__ == "__main__":
    unittest.main()
