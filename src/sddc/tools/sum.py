"""SUM (Supermicro Update Manager) tool wrapper."""

import os
import subprocess
import tempfile
from pathlib import Path

from sddc.tools.redfish import RedfishError


class SUMError(RedfishError):
    """SUM tool execution failure."""

    pass


# Known SUM binary locations (searched in order). `/usr/bin/sum` is
# DELIBERATELY excluded - that's GNU coreutils' checksum tool on Debian/
# Ubuntu, which collides with the SuperMicro binary's name and breaks
# every -i / -c / -u flag we pass. The provisioning role drops the real
# SUM under /var/www/html/provisioning/<rescue>/tools/sum so the rescue
# initramfs can pick it up; we look there first on the mgmt host too.
SUM_SEARCH_PATHS = [
    Path("/opt/supermicro/sum/sum"),
    Path("/usr/local/bin/sum"),
    Path("/usr/local/sbin/sum"),
    Path("/var/www/html/provisioning/ubuntu-rescue/tools/sum"),
    Path("/var/www/html/provisioning/alpine-rescue/tools/sum"),
    Path.home() / "claude" / "supermicro-sum-scripts" / "sum_2.14.0_Linux_x86_64" / "sum",
]


def _is_real_sum(path: str) -> bool:
    """Heuristic: a real SuperMicro `sum` binary is much larger than
    GNU coreutils' `sum`. The vendor's binary is ~40 MiB; the GNU one
    is ~50 KiB. Pick anything > 1 MiB."""
    try:
        return os.path.getsize(path) > 1 * 1024 * 1024
    except OSError:
        return False


def find_sum_binary():
    """Find the SUM binary, searching known paths."""
    for path in SUM_SEARCH_PATHS:
        s = str(path)
        if path.exists() and os.access(s, os.X_OK) and _is_real_sum(s):
            return s
    return None


def _run_sum(ip, user, password, command, extra_args=None, timeout=60):
    """Run a SUM command and return (success, stdout, stderr).

    Raises SUMError if the binary is not found.
    """
    binary = find_sum_binary()
    if not binary:
        raise SUMError("SUM tool not found. Searched: " + ", ".join(str(p) for p in SUM_SEARCH_PATHS))

    # Pass the password through SUM's `-f` (password file) option, never `-p`,
    # so it does not sit in the process argv where any local user can read it
    # from `ps` / /proc. `-f` reads the first line of a file as the password and
    # is distinct from the `--file` config option used by the command builders
    # above. The file is a transient 0600 temp file, removed straight after.
    fd, pw_path = tempfile.mkstemp(prefix="sum-pw-")
    try:
        with os.fdopen(fd, "w") as pw_file:
            pw_file.write(password or "")

        cmd = [binary, "-i", ip, "-u", user, "-f", pw_path, "-c", command]
        if extra_args:
            cmd.extend(extra_args)

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return result.returncode == 0, result.stdout, result.stderr
        except subprocess.TimeoutExpired:
            return False, "", f"SUM command timed out after {timeout}s"
        except Exception as e:
            return False, "", str(e)
    finally:
        try:
            os.unlink(pw_path)
        except OSError:
            pass


def raw_command(ip, user, password, raw_cmd, timeout=60):
    """Execute a SUM RawCommand (IPMI raw)."""
    return _run_sum(ip, user, password, "RawCommand", ["--raw", raw_cmd], timeout=timeout)


def get_bios_config(ip, user, password, output_file, timeout=120):
    """Retrieve current BIOS configuration to a file."""
    return _run_sum(
        ip,
        user,
        password,
        "GetCurrentBiosCfg",
        ["--file", output_file, "--overwrite"],
        timeout=timeout,
    )


def set_bios_config(ip, user, password, config_file, timeout=120):
    """Apply a BIOS configuration from file.

    Uses --skip_unknown which is only supported on C620+ chipsets.
    For older platforms (E200-8D / Broadwell-DE), use set_bios_config_raw().
    """
    return _run_sum(
        ip,
        user,
        password,
        "ChangeBiosCfg",
        ["--file", config_file, "--skip_unknown"],
        timeout=timeout,
    )


def set_bios_config_raw(ip, user, password, config_file, timeout=120):
    """Apply a BIOS configuration from file without --skip_unknown.

    Required for Broadwell-DE / C612 platforms (E200-8D) where
    --skip_unknown is not supported and may cause silent failures.
    """
    return _run_sum(
        ip,
        user,
        password,
        "ChangeBiosCfg",
        ["--file", config_file],
        timeout=timeout,
    )


def get_fixed_boot_cfg(ip, user, password, output_file, timeout=120):
    """Retrieve fixed boot order configuration via Redfish.

    Requires SFT-DCMS-SINGLE product key.
    """
    return _run_sum(
        ip,
        user,
        password,
        "GetFixedBootCfg",
        ["--redfish", "--file", output_file, "--overwrite"],
        timeout=timeout,
    )


def change_fixed_boot_cfg(ip, user, password, config_file, timeout=120):
    """Apply fixed boot order configuration via Redfish.

    Requires SFT-DCMS-SINGLE product key.
    """
    return _run_sum(
        ip,
        user,
        password,
        "ChangeFixedBootCfg",
        ["--redfish", "--file", config_file],
        timeout=timeout,
    )


def query_product_key(ip, user, password, timeout=30):
    """Query product keys on a node."""
    return _run_sum(ip, user, password, "QueryProductKey", timeout=timeout)


def activate_product_key(ip, user, password, key, timeout=30):
    """Activate a product key on a node."""
    return _run_sum(
        ip,
        user,
        password,
        "ActivateProductKey",
        ["--key", key],
        timeout=timeout,
    )


def clear_product_key(ip, user, password, key_index, timeout=30):
    """Clear a product key by index."""
    return _run_sum(
        ip,
        user,
        password,
        "ClearProductKey",
        ["--key_index", str(key_index)],
        timeout=timeout,
    )


def generate_product_key(mac_address, key_type="oob"):
    """Generate a product key for the given MAC address.

    Uses ~/go/bin/supermicro-product-key tool.
    """
    tool = Path.home() / "go" / "bin" / "supermicro-product-key"
    if not tool.exists():
        raise SUMError(
            f"supermicro-product-key not found at {tool}. "
            "Install with: go install github.com/zsrv/supermicro-product-key@latest"
        )

    mac_clean = mac_address.replace(":", "")

    if key_type == "oob":
        cmd = [str(tool), "oob", "encode", mac_clean]
    else:
        cmd = [str(tool), "nonjson", "encode", "--sku", key_type, mac_clean]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            return result.stdout.strip()
        raise SUMError(f"Key generation failed: {result.stderr.strip()}")
    except subprocess.TimeoutExpired:
        raise SUMError("Key generation timed out")
    except SUMError:
        raise
    except Exception as e:
        raise SUMError(f"Key generation error: {e}")


def get_bmc_config(ip, user, password, output_file, timeout=120):
    """Retrieve current BMC configuration to a file."""
    return _run_sum(
        ip,
        user,
        password,
        "GetBmcCfg",
        ["--file", output_file, "--overwrite"],
        timeout=timeout,
    )


def set_bmc_config(ip, user, password, config_file, timeout=120):
    """Apply a BMC configuration from file."""
    return _run_sum(
        ip,
        user,
        password,
        "ChangeBmcCfg",
        ["--file", config_file],
        timeout=timeout,
    )


def get_bmc_info(ip, user, password, timeout=60):
    """Get BMC firmware information."""
    return _run_sum(ip, user, password, "GetBmcInfo", timeout=timeout)


def get_bios_info(ip, user, password, timeout=60):
    """Get BIOS firmware information."""
    return _run_sum(ip, user, password, "GetBIOSInfo", timeout=timeout)


def get_dmi_info(ip, user, password, output_file, timeout=60):
    """Get DMI/SMBIOS information to a file."""
    return _run_sum(
        ip,
        user,
        password,
        "GetDmiInfo",
        ["--file", output_file, "--overwrite"],
        timeout=timeout,
    )


def run_arbitrary(ip, user, password, command, extra_args=None, timeout=60):
    """Run an arbitrary SUM command."""
    args = extra_args.split() if isinstance(extra_args, str) else extra_args
    return _run_sum(ip, user, password, command, args, timeout=timeout)
