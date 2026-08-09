"""Runtime GRUB boot mode control for PXE rescue.

Modifies per-node mode variables (mode_nodeN=local|rescue) in deployed
grub.cfg files.  Uses sudo tee since TFTP file is owned by dnsmasq and
HTTP file is owned by www-data.

Ansible is the source of truth -- re-running the netboot playbook resets
all modes to "local".
"""

import re
import subprocess
import threading

GRUB_CFG_FILES = [
    "/var/www/html/grub/grub.cfg",
    "/var/lib/tftpboot/grub.cfg",
]

_grub_lock = threading.Lock()


def set_node_mode(os_hostname, mode):
    """Set mode_<hostname>=local|rescue in all grub.cfg files."""
    if mode not in ("local", "rescue"):
        raise ValueError(f"Invalid mode: {mode!r} (must be 'local' or 'rescue')")

    pattern_str = rf"^(set mode_{re.escape(os_hostname)}=).*$"

    with _grub_lock:
        for path in GRUB_CFG_FILES:
            try:
                with open(path) as f:
                    content = f.read()
            except FileNotFoundError:
                continue

            new_content = re.sub(
                pattern_str,
                rf"\g<1>{mode}",
                content,
                flags=re.MULTILINE,
            )
            if new_content != content:
                proc = subprocess.run(
                    ["sudo", "tee", path],
                    input=new_content,
                    text=True,
                    capture_output=True,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"Failed to write {path}: {proc.stderr}")


def get_node_mode(os_hostname):
    """Read current boot mode for a node from the first available grub.cfg."""
    for path in GRUB_CFG_FILES:
        try:
            with open(path) as f:
                content = f.read()
        except FileNotFoundError:
            continue

        match = re.search(
            rf"^set mode_{re.escape(os_hostname)}=(\w+)",
            content,
            re.MULTILINE,
        )
        if match:
            return match.group(1)

    return "local"


def set_all_local():
    """Reset all nodes to local boot mode."""
    with _grub_lock:
        for path in GRUB_CFG_FILES:
            try:
                with open(path) as f:
                    content = f.read()
            except FileNotFoundError:
                continue

            new_content = re.sub(
                r"^(set mode_\w+=).*$",
                r"\g<1>local",
                content,
                flags=re.MULTILINE,
            )
            if new_content != content:
                subprocess.run(
                    ["sudo", "tee", path],
                    input=new_content,
                    text=True,
                    capture_output=True,
                )
