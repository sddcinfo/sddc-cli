"""Shared, Click-free helpers for IncusOS ISO provisioning.

Provisioning-config accessors plus the NVMe-staging / efibootmgr /
boot-order / IPMI building blocks used by the `install`, `provision`,
`discover-disks`, and `clean-staging` commands.

The poll/wait helpers (`_check_api_once`, `_wait_for_api_or_rescue`, …)
live in the package ``__init__`` rather than here so that
``unittest.mock.patch("sddc.commands.incusos_iso._check_api_once")``
rebinds the exact name those helpers resolve at call time.
"""

import json
import os
import subprocess
import time

import click

from sddc.config import ConfigError, load_cluster_config
from sddc.ssh import run_ssh


def _get_prov_config(config_dir=None):
    """Load provisioning config from cluster-config.json with defaults."""
    try:
        config = load_cluster_config(config_dir)
    except ConfigError:
        config = {}
    prov = config.get("provisioning", {})
    return {
        "api_port": config.get("incus", {}).get("api_port", 8443),
        "base_image": prov.get("image_dir", "/var/www/html/images") + "/incus-os-base.iso",
        "image_dir": prov.get("image_dir", "/var/www/html/images"),
    }


_prov = None


def _prov_cfg():
    global _prov
    if _prov is None:
        _prov = _get_prov_config()
    return _prov


def _api_port():
    return _prov_cfg()["api_port"]


def _image_dir():
    return _prov_cfg()["image_dir"]


def _base_image():
    return _prov_cfg()["base_image"]


# Timeout waiting for IncusOS API after install (seconds)
# Post-install API-up timeout. The IncusOS installer takes ~3-5 min to
# write partitions, then on first boot incus-osd downloads + installs
# the seed-listed apps (incus, incus-linstor on this cluster - ~400 MB
# total) over the local mirror, then starts the Incus daemon. Empirically
# 900s was too tight when apps install over a 1Gbit mgmt link with
# concurrent NVMe partition init; 1800s gives plenty of headroom without
# being so long that genuine failures wait forever.
INSTALL_API_TIMEOUT = 1800
INSTALL_POLL_INTERVAL = 10


# ---------------------------------------------------------------------------
# Shared helpers: NVMe staging, efibootmgr, boot order management
# ---------------------------------------------------------------------------


def _wait_for_rescue_ssh(node_ip, timeout=420):
    """Poll SSH every 15s until rescue is reachable or timeout."""
    from sddc.commands.rescue.boot_install import validate_ssh

    for attempt in range(timeout // 15):
        time.sleep(15)
        ok, _ = validate_ssh(node_ip, timeout=10)
        if ok:
            return True
        elapsed = (attempt + 1) * 15
        if elapsed % 60 == 0:
            click.echo(f"  ... {elapsed}s elapsed, retrying...")
    return False


def _wipe_nvme_aggressive(node_ip):
    """Aggressively wipe /dev/nvme0n1 to ensure a clean GPT.

    Uses blkdiscard (fast, firmware-level) when available, falling back to
    zeroing first+last 2MB. Then wipefs + sgdisk -Z + partprobe.
    """
    wipe_cmd = (
        # blkdiscard first: a firmware-level discard is fastest.
        "blkdiscard /dev/nvme0n1 2>/dev/null || ("
        # Fallback: zero first 2MB (primary GPT + superblocks)
        "dd if=/dev/zero of=/dev/nvme0n1 bs=1M count=2 conv=notrunc 2>/dev/null && "
        # Zero last 2MB (backup GPT)
        "dd if=/dev/zero of=/dev/nvme0n1 bs=1M "
        "seek=$(($(blockdev --getsize64 /dev/nvme0n1) / 1048576 - 2)) "
        "count=2 conv=notrunc 2>/dev/null"
        ") && "
        "wipefs -af /dev/nvme0n1 2>/dev/null; "
        # Formal GPT zap (creates fresh protective MBR)
        "sgdisk -Z /dev/nvme0n1 2>/dev/null; "
        # Sync kernel partition table
        "partprobe /dev/nvme0n1 2>/dev/null; "
        "sleep 1"
    )
    ok, _, stderr = run_ssh(node_ip, wipe_cmd, timeout=60)
    if not ok:
        raise Exception(f"NVMe aggressive wipe failed: {stderr.strip()}")


def _stage_nvme_installer(node_ip, iso_path):
    """Stage IncusOS installer ISO onto /dev/nvme0n1 via SSH.

    Parses the ISO GPT (2048-byte sectors), creates a 512-byte-sector GPT
    on the NVMe device, and streams each partition from the ISO.
    """
    from sddc.iso_utils import parse_iso_gpt

    partitions = parse_iso_gpt(iso_path)
    if not partitions:
        raise Exception(f"No partitions found in {iso_path}")
    click.echo(f"  ISO has {len(partitions)} partitions")

    # Aggressively wipe NVMe (zero GPT headers, signatures, sync kernel)
    click.echo("  Wiping /dev/nvme0n1...")
    _wipe_nvme_aggressive(node_ip)

    # Build single atomic sgdisk command for ALL partitions.
    # Using one sgdisk invocation avoids race conditions between separate
    # calls that each re-read/rewrite the GPT independently.
    sgdisk_args = []
    for p in partitions:
        start_512 = p["start_byte"] // 512
        end_512 = (p["start_byte"] + p["size_bytes"] - 512) // 512
        type_guid = str(p["type_guid"]).upper()
        unique_guid = str(p["unique_guid"]).upper()
        label = p["name"] or f"part{p['number']}"
        sgdisk_args.extend(
            [
                f"-n {p['number']}:{start_512}:{end_512}",
                f"-t {p['number']}:{type_guid}",
                f"-u {p['number']}:{unique_guid}",
                f'-c {p["number"]}:"{label}"',
            ]
        )

    full_cmd = "sgdisk " + " ".join(sgdisk_args) + " /dev/nvme0n1"
    click.echo(f"  Creating {len(partitions)} partitions on NVMe...")
    ok, stdout, stderr = run_ssh(node_ip, full_cmd, timeout=60)
    if not ok:
        # Retry once: re-wipe aggressively and try again
        click.echo("  Partition creation failed, retrying after re-wipe...")
        _wipe_nvme_aggressive(node_ip)
        ok, stdout, stderr = run_ssh(node_ip, full_cmd, timeout=60)
        if not ok:
            raise Exception(f"sgdisk partition creation failed: {stderr.strip()}")

    # Force kernel to re-read partition table
    ok, _, _ = run_ssh(node_ip, "partprobe /dev/nvme0n1 && sleep 1", timeout=15)
    if not ok:
        click.echo("  Warning: partprobe failed, continuing anyway")

    # Stream each partition from ISO to NVMe
    iso_size = os.path.getsize(iso_path)
    for p in partitions:
        pnum = p["number"]
        start = p["start_byte"]
        size = p["size_bytes"]
        name = p["name"] or f"part{pnum}"

        if start + size > iso_size:
            raise Exception(f"Partition {pnum} ({name}) extends beyond ISO: offset {start} + size {size} > {iso_size}")

        click.echo(f"  Streaming partition {pnum} ({name}): {size / (1024 * 1024):.1f} MB @ offset {start}...")

        from sddc.ssh import SSH_OPTS, get_ssh_key

        full_pipeline = subprocess.run(
            f"dd if={iso_path} bs=1M iflag=skip_bytes,count_bytes "
            f"skip={start} count={size} 2>/dev/null | "
            f"ssh {' '.join(SSH_OPTS)} -i {get_ssh_key()} root@{node_ip} "
            f"'dd of=/dev/nvme0n1p{pnum} bs=1M 2>/dev/null'",
            shell=True,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if full_pipeline.returncode != 0:
            raise Exception(f"Partition {pnum} ({name}) staging failed: {full_pipeline.stderr.strip()}")

    # Re-read partition table and verify
    run_ssh(node_ip, "partprobe /dev/nvme0n1 && sleep 1", timeout=15)

    ok, stdout, stderr = run_ssh(node_ip, "sgdisk -p /dev/nvme0n1 | grep -c '^ *[0-9]'", timeout=15)
    if ok:
        staged_count = int(stdout.strip())
        if staged_count != len(partitions):
            raise Exception(f"Verification failed: expected {len(partitions)} partitions, found {staged_count}")
        click.echo(f"  Verified: {staged_count} partitions staged on NVMe")
    else:
        click.echo("  Warning: could not verify partition count")

    # Verify ESP has the EFI binary
    verify_cmd = (
        "mkdir -p /mnt/nvme-esp && "
        "mount /dev/nvme0n1p1 /mnt/nvme-esp && "
        "ls -la /mnt/nvme-esp/EFI/BOOT/BOOTX64.EFI && "
        "umount /mnt/nvme-esp"
    )
    ok, stdout, stderr = run_ssh(node_ip, verify_cmd, timeout=15)
    if not ok:
        raise Exception(f"ESP verification failed: EFI/BOOT/BOOTX64.EFI not found on NVMe ESP. {stderr.strip()}")
    click.echo("  Verified: ESP contains EFI/BOOT/BOOTX64.EFI")


def _set_efibootmgr_bootnext(
    node_ip, device="/dev/nvme0n1", part=1, label="IncusOS Installer", loader="\\EFI\\BOOT\\BOOTX64.EFI"
):
    """Create EFI boot entry for NVMe installer and set BootNext.

    Also sets BootOrder to PXE-only so after installer reboots,
    the node falls through to PXE (deterministic).
    """
    from sddc.efi_utils import find_entry_by_label, find_pxe_entry

    # The kernel must see the NVMe partitions before the EFI entry is created.
    run_ssh(node_ip, "partprobe /dev/nvme0n1 && sleep 1", timeout=15)

    ok, efi_out, _ = run_ssh(node_ip, "efibootmgr -v", timeout=15)
    if ok:
        stale = find_entry_by_label(efi_out, label)
        if stale:
            run_ssh(node_ip, f"efibootmgr -b {stale} -B", timeout=15)
            click.echo(f"  Deleted stale installer entry: Boot{stale}")

    ok, efi_out, stderr = run_ssh(node_ip, "efibootmgr -v", timeout=15)
    if not ok:
        raise Exception(f"efibootmgr -v failed: {stderr.strip()}")

    pxe_entry = find_pxe_entry(efi_out)
    if not pxe_entry:
        raise Exception(f"No I350 PXE entry found in efibootmgr output. Entries:\n{efi_out}")

    create_cmd = f"efibootmgr -c -d {device} -p {part} -L '{label}' -l '{loader}'"
    ok, stdout, stderr = run_ssh(node_ip, create_cmd, timeout=15)
    if not ok:
        raise Exception(f"efibootmgr -c failed: {stderr.strip()}")

    ok, efi_out, _ = run_ssh(node_ip, "efibootmgr -v", timeout=15)
    if not ok:
        raise Exception("efibootmgr -v failed after creating entry")

    installer_entry = find_entry_by_label(efi_out, label)
    if not installer_entry:
        raise Exception(f"Created entry '{label}' not found in efibootmgr output. Output:\n{efi_out}")

    for line in efi_out.strip().split("\n"):
        if f"Boot{installer_entry}" in line and label in line:
            click.echo(f"  EFI entry: {line.strip()}")
            if "VenHw(" in line and "NVMe(" not in line and "Pci(" not in line:
                click.echo("  Warning: entry has VenHw() path -- firmware may not resolve it")
            break

    # Set BootNext to installer (one-time boot)
    ok, _, stderr = run_ssh(node_ip, f"efibootmgr -n {installer_entry}", timeout=15)
    if not ok:
        raise Exception(f"efibootmgr -n failed: {stderr.strip()}")

    # Set BootOrder to PXE only (installer is NOT in BootOrder)
    ok, _, stderr = run_ssh(node_ip, f"efibootmgr -o {pxe_entry}", timeout=15)
    if not ok:
        raise Exception(f"efibootmgr -o failed: {stderr.strip()}")

    click.echo(f"  BootNext={installer_entry} ({label}), BootOrder={pxe_entry} (PXE only)")


def _find_install_disk(node_ip):
    """Discover which physical disk holds an actual IncusOS install.

    Returns the kernel name (e.g. "sda" or "nvme1n1") of the disk
    whose GPT looks like a full IncusOS install (10+ partitions:
    ESP + seed + A-slot + B-slot + swap + ZFS pool/data), or None
    if no disk has one.

    Why partition count: incus-os install layout is deterministic -
    a staging-only ESP has 5 partitions, a full install has at least
    10 (the upstream installer adds B-slot triplet + swap + zfs pool
    + data partition for `local`). 6+ is the safe threshold.
    """
    for dev in ("sda", "nvme0n1", "nvme1n1"):
        ok, count_out, _ = run_ssh(node_ip, f"lsblk -ln -o NAME /dev/{dev} 2>/dev/null | wc -l", timeout=15)
        if not ok:
            continue
        nparts_total = int(count_out.strip()) if count_out.strip().isdigit() else 0
        nparts = max(nparts_total - 1, 0)  # subtract the disk itself
        if nparts >= 6:
            return dev
    return None


def _finalize_boot_order(node_ip):
    """Set BootOrder = Disk + PXE, then delete installer entry.

    Discovery rule: scan sda / nvme0n1 / nvme1n1 in that order for a
    disk whose GPT looks like a full IncusOS install (10+ partitions).
    The previous behaviour assumed install always landed on /dev/sda
    and called `efibootmgr -c -d /dev/sda -p 1 ...` blindly - when
    the install actually landed on an NVMe (seen on node4 because the
    upstream installer's id-link substring match misses SATA SSDs
    whose lsblk reports the wwn-0x... form rather than the
    ata-Model... form), that command failed with "Could not prepare
    Boot variable: No such file or directory" because /dev/sda1
    doesn't exist, leaving BootOrder as PXE-only and the system
    falling through to the rescue env on every power-cycle.

    Order matters: set BootOrder FIRST (including disk), THEN delete
    the installer entry. This ensures deterministic boot even if
    deletion fails.
    """
    from sddc.efi_utils import find_disk_entry, find_entry_by_label, find_pxe_entry

    ok, efi_out, stderr = run_ssh(node_ip, "efibootmgr -v", timeout=15)
    if not ok:
        raise Exception(f"efibootmgr -v failed: {stderr.strip()}")

    pxe_entry = find_pxe_entry(efi_out)
    if not pxe_entry:
        raise Exception("No I350 PXE entry found for BootOrder")

    disk_entry = find_disk_entry(efi_out)
    if not disk_entry:
        # No auto-registered disk entry - locate the actual install disk
        # and create one pointing at its ESP. Try systemd-boot's path
        # first (\EFI\SYSTEMD\SYSTEMD-BOOTX64.EFI, the IncusOS runtime
        # bootloader); fall back to the removable-media path
        # (\EFI\BOOT\BOOTX64.EFI) if that fails.
        install_dev = _find_install_disk(node_ip)
        if install_dev:
            click.echo(f"  No disk entry found, creating one for /dev/{install_dev}...")
            for label, loader in [
                (f"IncusOS {install_dev.upper()}", "\\EFI\\SYSTEMD\\SYSTEMD-BOOTX64.EFI"),
                (f"IncusOS {install_dev.upper()} (fallback)", "\\EFI\\BOOT\\BOOTX64.EFI"),
            ]:
                ok, _, stderr = run_ssh(
                    node_ip,
                    f"efibootmgr -c -d /dev/{install_dev} -p 1 -L '{label}' -l '{loader}'",
                    timeout=15,
                )
                if ok:
                    ok, efi_out, _ = run_ssh(node_ip, "efibootmgr -v", timeout=15)
                    disk_entry = find_disk_entry(efi_out) if ok else None
                    if not disk_entry:
                        disk_entry = find_entry_by_label(efi_out, label) if ok else None
                    if disk_entry:
                        click.echo(f"  Created disk entry: Boot{disk_entry} -> /dev/{install_dev}{loader}")
                        break
                else:
                    click.echo(f"  efibootmgr -c (loader={loader}) failed: {stderr.strip()}")
            if not disk_entry:
                click.echo("  Warning: could not create any disk EFI entry - node will fall to PXE")
        else:
            click.echo("  Warning: no disk has an IncusOS install layout - node will fall to PXE")

    if disk_entry:
        boot_order = f"{disk_entry},{pxe_entry}"
    else:
        boot_order = pxe_entry

    # SET BootOrder FIRST
    ok, _, stderr = run_ssh(node_ip, f"efibootmgr -o {boot_order}", timeout=15)
    if not ok:
        raise Exception(f"efibootmgr -o failed: {stderr.strip()}")
    click.echo(f"  BootOrder set: {boot_order}")

    # THEN delete installer entry
    installer_entry = find_entry_by_label(efi_out, "IncusOS Installer")
    if installer_entry:
        ok, _, stderr = run_ssh(node_ip, f"efibootmgr -b {installer_entry} -B", timeout=15)
        if ok:
            click.echo(f"  Deleted installer entry: Boot{installer_entry}")
        else:
            click.echo(f"  Warning: could not delete installer entry: {stderr.strip()}")
    else:
        click.echo("  No installer entry found to delete")


def _clear_ipmi_override(console_ip, username, password):
    """Clear IPMI boot device override (set Boot Flag NOT Valid)."""
    from sddc.tools.ipmitool import run_raw

    raw_cmd = "raw 0x00 0x08 0x05 0x00 0x00 0x00 0x00 0x00"
    success, stdout, stderr = run_raw(console_ip, username, password, raw_cmd)
    if not success:
        click.echo(f"  Warning: IPMI clear-override failed: {(stdout + stderr).strip()}")
    else:
        click.echo("  IPMI boot override cleared")


def _wipe_nvme_staging(node_ip):
    """Wipe NVMe drives that hold a staging-installer GPT (5-partition
    layout: ESP + seed-data + verity_sig + verity + IncusOS_root).
    Skip NVMe drives that hold a full IncusOS RUNTIME install
    (10+ partitions: ESP + seed + A-slot + B-slot + swap + zfs + data).

    Prior behaviour wiped both NVMe drives unconditionally, which was
    correct when install always landed on /dev/sda but destructive when
    it landed on an NVMe (rare upstream installer quirk we've seen on
    nodes whose SATA disk's by-id symlink form mismatched the seed's
    target.id literal - install picked an NVMe instead).

    Detection rule: if the NVMe has 6 or more partitions, treat it as
    an install - keep it. The staging GPT is exactly 5 partitions; a
    real install carries swap + ZFS pool slots that push the count
    well past that.
    """
    for dev in ["nvme0n1", "nvme1n1"]:
        ok, count_out, _ = run_ssh(node_ip, f"lsblk -ln -o NAME /dev/{dev} 2>/dev/null | wc -l", timeout=15)
        nparts_total = int(count_out.strip()) if ok and count_out.strip().isdigit() else 0
        # subtract 1 for the disk itself (lsblk includes /dev/nvme0n1 in -ln output)
        nparts = max(nparts_total - 1, 0)
        if nparts >= 6:
            click.echo(f"  /dev/{dev}: {nparts} partitions (looks like a full IncusOS install) - keeping")
            continue
        click.echo(f"  /dev/{dev}: {nparts} partitions (staging or empty) - wiping")
        wipe_cmd = (
            f"blkdiscard /dev/{dev} 2>/dev/null || ("
            f"dd if=/dev/zero of=/dev/{dev} bs=1M count=2 conv=notrunc 2>/dev/null; "
            f"dd if=/dev/zero of=/dev/{dev} bs=1M "
            f"seek=$(($(blockdev --getsize64 /dev/{dev}) / 1048576 - 2)) "
            f"count=2 conv=notrunc 2>/dev/null); "
            f"wipefs -af /dev/{dev} 2>/dev/null; "
            f"sgdisk -Z /dev/{dev} 2>/dev/null; "
            f"true"
        )
        run_ssh(node_ip, wipe_cmd, timeout=60)
    run_ssh(node_ip, "partprobe 2>/dev/null; sleep 1", timeout=15)
    click.echo("  NVMe staging wipe complete")


def _parse_disk_id(ls_output, boot_dev):
    """Parse ls -la output to find best disk ID for a device.

    IncusOS installer uses lsblk ID_LINK which returns the shortest
    /dev/disk/by-id/ symlink. Priority: scsi- > ata- > wwn-.
    The installer matches via strings.Contains(device.ID, target.ID).
    Skips partition entries (-partN).
    """
    scsi_ids = []
    ata_ids = []
    wwn_ids = []
    for line in ls_output.strip().split("\n"):
        line = line.strip()
        if "-part" in line:
            continue
        if f"/{boot_dev}" not in line and not line.endswith(boot_dev):
            continue
        parts = line.split()
        for part in parts:
            name = part.split("/")[-1] if "/" in part else part
            if name.startswith("scsi-"):
                scsi_ids.append(name)
            elif name.startswith("ata-"):
                ata_ids.append(name)
            elif name.startswith("wwn-"):
                wwn_ids.append(name)
    # Prefer scsi- (IncusOS installer's lsblk ID_LINK format)
    return scsi_ids[0] if scsi_ids else ata_ids[0] if ata_ids else wwn_ids[0] if wwn_ids else None


def _update_nodes_json(config_dir, updated_ids):
    """Update boot_disk_id fields in nodes.json."""
    nodes_path = os.path.join(config_dir, "nodes.json")
    with open(nodes_path) as f:
        data = json.load(f)

    for node_entry in data.get("nodes", []):
        hostname = node_entry.get("hostname", "")
        if hostname in updated_ids:
            node_entry["boot_disk_id"] = updated_ids[hostname]

    with open(nodes_path, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
