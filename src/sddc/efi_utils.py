"""EFI boot entry parsing utilities.

Parses efibootmgr -v output to find specific boot entries by NIC model,
disk type, or label. Returns 4-digit hex entry numbers for use with
efibootmgr -o/-n/-b commands.
"""

import re


def find_pxe_entry(efibootmgr_output: str, nic_model: str = "I350") -> str | None:
    """Find PXE boot entry for specific NIC model.

    Searches for entries matching the NIC model name and IPv4 protocol.
    On SuperMicro E200-8D, management NIC is I350 (igb driver).
    Storage NICs are X520/X550 (ixgbe driver) and should NOT be matched.

    Args:
        efibootmgr_output: Full output of `efibootmgr -v`
        nic_model: NIC model string to match (default: "I350")

    Returns:
        4-digit hex entry number (e.g., "000E") or None if not found.
    """
    pattern = re.compile(
        r"^Boot([0-9A-Fa-f]{4})\*?\s+.*" + re.escape(nic_model) + r".*IPv4",
        re.IGNORECASE,
    )
    for line in efibootmgr_output.splitlines():
        match = pattern.match(line)
        if match:
            return match.group(1).upper()
    return None


def find_disk_entry(
    efibootmgr_output: str,
    exclude: list[str] | None = None,
) -> str | None:
    """Find disk boot entry excluding temporary entries.

    Searches for entries matching common disk/OS bootloader names:
    Linux Boot Manager, systemd-boot, IncusOS, ubuntu, GRUB.
    Excludes entries containing any string in the exclude list.

    Args:
        efibootmgr_output: Full output of `efibootmgr -v`
        exclude: List of strings to exclude (default: ["Installer", "NVMe"])

    Returns:
        4-digit hex entry number or None if not found.
    """
    if exclude is None:
        exclude = ["Installer", "NVMe"]

    disk_pattern = re.compile(
        r"^Boot([0-9A-Fa-f]{4})\*?\s+.*"
        r"(Linux Boot Manager|systemd-boot|IncusOS|ubuntu|GRUB)",
        re.IGNORECASE,
    )
    for line in efibootmgr_output.splitlines():
        match = disk_pattern.match(line)
        if not match:
            continue
        if any(ex.lower() in line.lower() for ex in exclude):
            continue
        return match.group(1).upper()
    return None


def find_entry_by_label(efibootmgr_output: str, label: str) -> str | None:
    """Find boot entry by exact label match.

    Args:
        efibootmgr_output: Full output of `efibootmgr -v`
        label: Exact label to search for (e.g., "IncusOS Installer")

    Returns:
        4-digit hex entry number or None if not found.
    """
    pattern = re.compile(
        r"^Boot([0-9A-Fa-f]{4})\*?\s+" + re.escape(label) + r"\s",
        re.IGNORECASE,
    )
    for line in efibootmgr_output.splitlines():
        match = pattern.match(line)
        if match:
            return match.group(1).upper()
    # Also try matching at end of line (no trailing space)
    pattern_eol = re.compile(
        r"^Boot([0-9A-Fa-f]{4})\*?\s+" + re.escape(label) + r"$",
        re.IGNORECASE,
    )
    for line in efibootmgr_output.splitlines():
        match = pattern_eol.match(line)
        if match:
            return match.group(1).upper()
    return None
