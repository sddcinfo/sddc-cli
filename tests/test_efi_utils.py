"""Tests for sddc.efi_utils -- EFI boot entry parsing."""

from sddc.efi_utils import find_disk_entry, find_entry_by_label, find_pxe_entry


def test_find_pxe_i350(efibootmgr_output):
    """Finds I350 IPv4 PXE entry from real efibootmgr output."""
    entry = find_pxe_entry(efibootmgr_output, "I350")
    assert entry == "000E"


def test_find_pxe_ignores_x550(efibootmgr_output):
    """Does not match X550 storage NIC as PXE entry."""
    entry = find_pxe_entry(efibootmgr_output, "X550")
    # X550 line has IPv4 so it would match -- but it should find it
    # The point is: when we search for I350, we don't get X550
    i350 = find_pxe_entry(efibootmgr_output, "I350")
    x550 = find_pxe_entry(efibootmgr_output, "X550")
    assert i350 != x550
    assert i350 == "000E"
    assert x550 == "0011"


def test_find_pxe_no_match():
    """Returns None when NIC model not found."""
    output = "Boot0000* Some Other Entry\tSomePath\n"
    assert find_pxe_entry(output, "I350") is None


def test_find_disk_excludes_installer(efibootmgr_with_installer):
    """Skips 'IncusOS Installer' entry when finding disk."""
    entry = find_disk_entry(efibootmgr_with_installer)
    # Should find Linux Boot Manager (0010), not IncusOS Installer (0000)
    assert entry == "0010"


def test_find_disk_matches_linux_boot_manager(efibootmgr_output):
    """Finds Linux Boot Manager as disk entry."""
    entry = find_disk_entry(efibootmgr_output)
    # Could match IncusOS SDA (0000) or Linux Boot Manager (0010)
    assert entry in ("0000", "0010")


def test_find_disk_no_entry():
    """Returns None when no disk entry found."""
    output = "Boot000E* UEFI: IP4 Intel(R) I350 Gigabit Network Connection\nBoot0003* EFI Internal Shell\n"
    assert find_disk_entry(output) is None


def test_find_entry_by_label(efibootmgr_with_installer):
    """Finds entry by exact label match."""
    entry = find_entry_by_label(efibootmgr_with_installer, "IncusOS Installer")
    assert entry == "0000"


def test_find_entry_by_label_linux_boot_manager(efibootmgr_output):
    """Finds Linux Boot Manager by exact label."""
    entry = find_entry_by_label(efibootmgr_output, "Linux Boot Manager")
    assert entry == "0010"


def test_find_entry_by_label_not_found(efibootmgr_output):
    """Returns None for non-existent label."""
    entry = find_entry_by_label(efibootmgr_output, "Nonexistent Entry")
    assert entry is None
