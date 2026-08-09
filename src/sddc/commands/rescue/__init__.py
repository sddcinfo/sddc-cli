"""Rescue environment commands - split into focused sub-modules."""

import click

from sddc.ssh import get_provisioning_server, run_ssh


def _ensure_sum(node_ip):
    """Ensure SUM is available on the rescue node. Downloads if missing."""
    check_cmd = "test -x /usr/local/bin/sum && echo OK"
    success, stdout, _ = run_ssh(node_ip, check_cmd)
    if success and "OK" in stdout:
        return True

    dl_cmd = (
        "mkdir -p /opt/sum && "
        f"curl -sfL -o /opt/sum/sum http://{get_provisioning_server()}/provisioning/ubuntu-rescue/tools/sum && "
        "chmod +x /opt/sum/sum && "
        "ln -sf /opt/sum/sum /usr/local/bin/sum && "
        "echo OK"
    )
    success, stdout, stderr = run_ssh(node_ip, dl_cmd)
    if success and "OK" in stdout:
        return True
    return False


@click.group()
def rescue():
    """Ubuntu Linux rescue environment commands."""
    pass


from sddc.commands.rescue.audit import audit, dmi_set
from sddc.commands.rescue.bios_config import bios_compare, bios_get, bios_set
from sddc.commands.rescue.bmc_config import bmc_compare, bmc_get, bmc_normalize, bmc_reset, bmc_set
from sddc.commands.rescue.boot_install import boot, set_grub_mode, wait_ssh
from sddc.commands.rescue.disk_ops import disk_info, wipe_disks
from sddc.commands.rescue.efi import (
    efi_boot_disk,
    efi_boot_pxe,
    secureboot_cleanup,
    secureboot_prepare,
    secureboot_status,
)
from sddc.commands.rescue.hw_diag import hw_check, hw_stress
from sddc.commands.rescue.ipmi_raw import ipmi_raw
from sddc.commands.rescue.status_ssh import ssh_cmd, status
from sddc.commands.rescue.tpm import tpm_clear, tpm_status

rescue.add_command(boot)
rescue.add_command(set_grub_mode, name="set-grub-mode")
rescue.add_command(wait_ssh, name="wait-ssh")
rescue.add_command(status)
rescue.add_command(ssh_cmd, name="ssh")
rescue.add_command(wipe_disks, name="wipe-disks")
rescue.add_command(disk_info, name="disk-info")
rescue.add_command(bios_get, name="bios-get")
rescue.add_command(bios_set, name="bios-set")
rescue.add_command(bios_compare, name="bios-compare")
rescue.add_command(bmc_get, name="bmc-get")
rescue.add_command(bmc_set, name="bmc-set")
rescue.add_command(bmc_compare, name="bmc-compare")
rescue.add_command(bmc_reset, name="bmc-reset")
rescue.add_command(bmc_normalize, name="bmc-normalize")
rescue.add_command(tpm_clear, name="tpm-clear")
rescue.add_command(tpm_status, name="tpm-status")
rescue.add_command(efi_boot_pxe, name="efi-boot-pxe")
rescue.add_command(efi_boot_disk, name="efi-boot-disk")
rescue.add_command(secureboot_status, name="secureboot-status")
rescue.add_command(secureboot_prepare, name="secureboot-prepare")
rescue.add_command(secureboot_cleanup, name="secureboot-cleanup")
rescue.add_command(hw_check, name="hw-check")
rescue.add_command(hw_stress, name="hw-stress")
rescue.add_command(audit)
rescue.add_command(dmi_set, name="dmi-set")
rescue.add_command(ipmi_raw, name="ipmi-raw")
