"""EFI boot management and Secure Boot status commands."""

import click

from sddc.config import _PROJECT_DIR
from sddc.context import pass_context, run_on_nodes_ssh
from sddc.ssh import run_ssh, scp_to


@click.command()
@pass_context
def efi_boot_pxe(nctx):
    """Set next boot to PXE via in-band efibootmgr on rescue node(s)."""

    def _op(node):
        if not node.os_ip:
            return {"node": node.hostname, "success": False, "error": "No os_ip configured"}

        cmd = (
            "if ! command -v efibootmgr >/dev/null 2>&1; then "
            "  echo 'ERROR: efibootmgr not installed'; exit 1; "
            "fi; "
            "PXE_ENTRY=$(efibootmgr -v 2>/dev/null | grep -iE 'PXE|Network|IPv4|UEFI.*LAN|EFI Network' | head -1 | grep -o 'Boot[0-9A-Fa-f]*' | sed 's/Boot//'); "
            'if [ -z "$PXE_ENTRY" ]; then '
            "  echo 'Current boot entries:'; efibootmgr -v 2>&1; "
            "  echo ''; echo 'ERROR: No PXE/Network boot entry found'; exit 1; "
            "fi; "
            'echo "Found PXE entry: Boot${PXE_ENTRY}"; '
            'efibootmgr -n "$PXE_ENTRY" 2>&1 && '
            'echo "EFI_BOOT_PXE_OK: BootNext set to ${PXE_ENTRY}" && '
            "echo ''; echo 'Current state:'; efibootmgr 2>&1"
        )

        click.echo(f"[{node.hostname}] Setting EFI BootNext to PXE...")
        success, stdout, stderr = run_ssh(node.os_ip, cmd)

        if success and "EFI_BOOT_PXE_OK" in stdout:
            return {
                "node": node.hostname,
                "success": True,
                "data": {"message": f"EFI BootNext set to PXE on {node.hostname}", "output": stdout.strip()},
            }
        else:
            return {
                "node": node.hostname,
                "success": False,
                "error": f"efibootmgr failed: {stdout.strip()} {stderr.strip()}",
            }

    run_on_nodes_ssh(nctx, _op, label="efi-boot-pxe")


@click.command()
@pass_context
def efi_boot_disk(nctx):
    """Set next boot to first disk via in-band efibootmgr on rescue node(s)."""

    def _op(node):
        if not node.os_ip:
            return {"node": node.hostname, "success": False, "error": "No os_ip configured"}

        cmd = (
            "if ! command -v efibootmgr >/dev/null 2>&1; then "
            "  echo 'ERROR: efibootmgr not installed'; exit 1; "
            "fi; "
            "DISK_ENTRY=$(efibootmgr -v 2>/dev/null | grep -iE 'ubuntu|proxmox|incus|nvme|ssd|HD|Hard|SATA|GRUB|systemd-boot|shim' | head -1 | grep -o 'Boot[0-9A-Fa-f]*' | sed 's/Boot//'); "
            'if [ -z "$DISK_ENTRY" ]; then '
            "  DISK_ENTRY=$(efibootmgr 2>/dev/null | grep 'BootOrder' | tr ',' '\\n' | sed 's/BootOrder: //' | while read e; do "
            "    efibootmgr -v 2>/dev/null | grep \"Boot${e}\" | grep -ivE 'PXE|Network|IPv4' | head -1 | grep -o 'Boot[0-9A-Fa-f]*' | sed 's/Boot//' && break; "
            "  done); "
            "fi; "
            'if [ -z "$DISK_ENTRY" ]; then '
            "  echo 'Current boot entries:'; efibootmgr -v 2>&1; "
            "  echo ''; echo 'ERROR: No disk boot entry found'; exit 1; "
            "fi; "
            'echo "Found disk entry: Boot${DISK_ENTRY}"; '
            'efibootmgr -n "$DISK_ENTRY" 2>&1 && '
            'echo "EFI_BOOT_DISK_OK: BootNext set to ${DISK_ENTRY}" && '
            "echo ''; echo 'Current state:'; efibootmgr 2>&1"
        )

        click.echo(f"[{node.hostname}] Setting EFI BootNext to disk...")
        success, stdout, stderr = run_ssh(node.os_ip, cmd)

        if success and "EFI_BOOT_DISK_OK" in stdout:
            return {
                "node": node.hostname,
                "success": True,
                "data": {"message": f"EFI BootNext set to disk on {node.hostname}", "output": stdout.strip()},
            }
        else:
            return {
                "node": node.hostname,
                "success": False,
                "error": f"efibootmgr failed: {stdout.strip()} {stderr.strip()}",
            }

    run_on_nodes_ssh(nctx, _op, label="efi-boot-disk")


@click.command()
@pass_context
def secureboot_status(nctx):
    """Check Secure Boot status and keys on rescue node(s)."""

    def _op(node):
        if not node.os_ip:
            return {"node": node.hostname, "success": False, "error": "No os_ip configured"}

        cmd = (
            "echo '=== EFI Mode ==='; "
            "if [ -d /sys/firmware/efi ]; then echo 'UEFI boot: yes'; else echo 'UEFI boot: no (legacy BIOS)'; fi; "
            "echo ''; "
            "echo '=== Secure Boot State ==='; "
            "if [ -f /sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c ]; then "
            "  SB=$(od -An -t u1 -j4 -N1 /sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c 2>/dev/null | tr -d ' '); "
            "  if [ \"$SB\" = '1' ]; then echo 'Secure Boot: ENABLED'; else echo 'Secure Boot: DISABLED'; fi; "
            "else "
            "  echo 'Secure Boot: status unavailable'; "
            "fi; "
            "echo ''; "
            "echo '=== Setup Mode ==='; "
            "if [ -f /sys/firmware/efi/efivars/SetupMode-8be4df61-93ca-11d2-aa0d-00e098032b8c ]; then "
            "  SM=$(od -An -t u1 -j4 -N1 /sys/firmware/efi/efivars/SetupMode-8be4df61-93ca-11d2-aa0d-00e098032b8c 2>/dev/null | tr -d ' '); "
            "  if [ \"$SM\" = '1' ]; then echo 'Setup Mode: YES (keys can be enrolled)'; else echo 'Setup Mode: NO (User Mode)'; fi; "
            "else "
            "  echo 'Setup Mode: status unavailable'; "
            "fi; "
            "echo ''; "
            "echo '=== Enrolled Keys ==='; "
            "efi-readvar 2>&1 || echo 'efi-readvar not available'; "
            "echo ''; "
            "echo '=== Certificate Counts ==='; "
            "for var in PK KEK db dbx; do "
            "  COUNT=$(efi-readvar -v \"$var\" 2>/dev/null | grep -c 'Signature [0-9]'); "
            '  echo "$var: $COUNT cert(s)"; '
            "done; "
            "echo ''; "
            "echo '=== EFI Boot Entries ==='; "
            "efibootmgr -v 2>&1 || echo 'efibootmgr not available'"
        )

        success, stdout, stderr = run_ssh(node.os_ip, cmd)
        if success:
            return {"node": node.hostname, "success": True, "data": {"output": stdout.strip()}}
        else:
            return {"node": node.hostname, "success": False, "error": f"Secure boot check failed: {stderr.strip()}"}

    run_on_nodes_ssh(nctx, _op, label="secureboot-status")


@click.command()
@click.option(
    "--confirm",
    is_flag=True,
    required=True,
    help="Required safety flag to confirm destructive NVMe partition creation.",
)
@pass_context
def secureboot_prepare(nctx, confirm):
    """Stage Secure Boot certificate files onto NVMe FAT32 partition for BIOS enrollment.

    Stages 3 individual DER certificates as .cer files on a FAT32 partition
    labeled SBKEYS. In BIOS, enroll each using: Key Management > Authorized
    Signatures (db) > Append > No > browse to file > Public Key Certificate.
    """
    import os

    sb_dir = _PROJECT_DIR / "secure-boot"
    # Map source .der files to target .cer filenames for BIOS compatibility
    cert_files = [
        (sb_dir / "MOK.der", "MOK.cer"),
        (sb_dir / "incusos-db-2026.der", "INCUS26.cer"),
        (sb_dir / "canonical-signing.der", "CANON.cer"),
    ]

    # Every source cert must exist before any node is touched.
    for src, _ in cert_files:
        if not os.path.isfile(src):
            from sddc.output import SddcError

            raise SddcError(f"Certificate not found: {src}", json_mode=nctx.json_mode)

    def _op(node):
        if not node.os_ip:
            return {"node": node.hostname, "success": False, "error": "No os_ip configured"}

        click.echo(f"[{node.hostname}] Verifying rescue mode...")
        success, stdout, _ = run_ssh(node.os_ip, "grep -qE 'toram|casper' /proc/cmdline && echo RESCUE_OK")
        if not success or "RESCUE_OK" not in stdout:
            return {"node": node.hostname, "success": False, "error": "Node is not in rescue mode"}

        click.echo(f"[{node.hostname}] Discovering NVMe device...")
        success, stdout, _ = run_ssh(
            node.os_ip, "lsblk -dnpo NAME,TYPE | grep disk | grep nvme | head -1 | awk '{print $1}'"
        )
        nvme = stdout.strip()
        if not success or not nvme:
            return {"node": node.hostname, "success": False, "error": "No NVMe device found"}

        click.echo(f"[{node.hostname}] Found NVMe: {nvme}")

        success, stdout, _ = run_ssh(node.os_ip, f"lsblk -o LABEL {nvme} 2>/dev/null | grep -q SBKEYS && echo EXISTS")
        if success and "EXISTS" in stdout:
            click.echo(f"[{node.hostname}] SBKEYS partition already exists, skipping partition creation")
        else:
            click.echo(f"[{node.hostname}] Creating 100MB FAT32 partition...")
            partition_cmd = (
                f"sgdisk -Z {nvme} 2>/dev/null; "
                f"sgdisk -n 1:0:+100M -t 1:EF00 {nvme} && "
                f"partprobe {nvme} && sleep 1 && "
                f"mkfs.vfat -F 32 -n SBKEYS {nvme}p1 && "
                "echo PARTITION_OK"
            )
            success, stdout, stderr = run_ssh(node.os_ip, partition_cmd)
            if not success or "PARTITION_OK" not in stdout:
                return {
                    "node": node.hostname,
                    "success": False,
                    "error": f"Partition creation failed: {stdout.strip()} {stderr.strip()}",
                }

        # Mount partition
        click.echo(f"[{node.hostname}] Mounting SBKEYS partition...")
        mount_cmd = f"mkdir -p /mnt/sbkeys && mount {nvme}p1 /mnt/sbkeys && echo MOUNT_OK"
        success, stdout, _ = run_ssh(node.os_ip, mount_cmd)
        if not success or "MOUNT_OK" not in stdout:
            return {"node": node.hostname, "success": False, "error": "Failed to mount SBKEYS partition"}

        click.echo(f"[{node.hostname}] Copying 3 certificate files...")
        for src, dest_name in cert_files:
            ok, err = scp_to(str(src), node.os_ip, f"/mnt/sbkeys/{dest_name}")
            if not ok:
                run_ssh(node.os_ip, "umount /mnt/sbkeys 2>/dev/null; true")
                return {"node": node.hostname, "success": False, "error": f"SCP failed for {dest_name}: {err}"}

        success, stdout, _ = run_ssh(
            node.os_ip, "ls -la /mnt/sbkeys/*.cer && sync && umount /mnt/sbkeys && echo STAGED_OK"
        )
        if success and "STAGED_OK" in stdout:
            staged = [name for _, name in cert_files]
            return {
                "node": node.hostname,
                "success": True,
                "data": {
                    "message": f"3 certificates staged on {nvme}p1",
                    "files": staged,
                    "instructions": "BIOS: Security > Secure Boot Mode=Customized > Key Management > db > Append > No > select .cer > Public Key Certificate",
                },
            }
        else:
            run_ssh(node.os_ip, "umount /mnt/sbkeys 2>/dev/null; true")
            return {"node": node.hostname, "success": False, "error": "Failed to verify staged certificate files"}

    run_on_nodes_ssh(nctx, _op, label="secureboot-prepare")


@click.command()
@click.option("--confirm", is_flag=True, required=True, help="Required safety flag to confirm partition deletion.")
@pass_context
def secureboot_cleanup(nctx, confirm):
    """Remove SBKEYS staging partition from NVMe after key enrollment."""

    def _op(node):
        if not node.os_ip:
            return {"node": node.hostname, "success": False, "error": "No os_ip configured"}

        click.echo(f"[{node.hostname}] Verifying rescue mode...")
        success, stdout, _ = run_ssh(node.os_ip, "grep -qE 'toram|casper' /proc/cmdline && echo RESCUE_OK")
        if not success or "RESCUE_OK" not in stdout:
            return {"node": node.hostname, "success": False, "error": "Node is not in rescue mode"}

        click.echo(f"[{node.hostname}] Discovering NVMe device...")
        success, stdout, _ = run_ssh(
            node.os_ip, "lsblk -dnpo NAME,TYPE | grep disk | grep nvme | head -1 | awk '{print $1}'"
        )
        nvme = stdout.strip()
        if not success or not nvme:
            return {"node": node.hostname, "success": False, "error": "No NVMe device found"}

        click.echo(f"[{node.hostname}] Looking for SBKEYS partition on {nvme}...")
        success, stdout, _ = run_ssh(node.os_ip, f"lsblk -o NAME,LABEL {nvme} -rn | grep SBKEYS | awk '{{print $1}}'")
        part = stdout.strip()
        if not part:
            return {"node": node.hostname, "success": False, "error": "No SBKEYS partition found"}

        cleanup_cmd = (
            f"umount /dev/{part} 2>/dev/null; true; "
            f"PARTNUM=$(echo {part} | grep -o '[0-9]*$'); "
            f"sgdisk -d $PARTNUM {nvme} && "
            f"partprobe {nvme} && "
            "echo CLEANUP_OK"
        )
        click.echo(f"[{node.hostname}] Removing SBKEYS partition ({part})...")
        success, stdout, stderr = run_ssh(node.os_ip, cleanup_cmd)

        if success and "CLEANUP_OK" in stdout:
            return {
                "node": node.hostname,
                "success": True,
                "data": {"message": f"SBKEYS partition removed from {nvme}"},
            }
        else:
            return {
                "node": node.hostname,
                "success": False,
                "error": f"Cleanup failed: {stdout.strip()} {stderr.strip()}",
            }

    run_on_nodes_ssh(nctx, _op, label="secureboot-cleanup")
