"""TPM management commands."""

import click

from sddc.context import pass_context, run_on_nodes_ssh
from sddc.ssh import run_ssh


@click.command()
@click.option("--confirm", is_flag=True, required=True, help="Required safety flag to confirm TPM clear.")
@pass_context
def tpm_clear(nctx, confirm):
    """Clear TPM 2.0 on rescue node(s) via in-band tpm2-tools."""

    def _op(node):
        if not node.os_ip:
            return {"node": node.hostname, "success": False, "error": "No os_ip configured"}

        cmd = (
            "if ! command -v tpm2_clear >/dev/null 2>&1; then "
            "  echo 'ERROR: tpm2-tools not installed'; exit 1; "
            "fi; "
            "echo 'TPM info:'; tpm2_getcap properties-fixed 2>&1 | grep -E 'TPM2_PT_MANUFACTURER|TPM2_PT_FIRMWARE' || true; "
            "echo '---'; "
            "if tpm2_clear 2>&1; then "
            "  echo 'TPM_CLEAR_OK: TPM cleared via lockout hierarchy'; "
            "else "
            "  echo 'Lockout clear failed, trying PPI request...'; "
            "  if [ -f /sys/class/tpm/tpm0/ppi/request ]; then "
            "    echo 5 > /sys/class/tpm/tpm0/ppi/request && "
            "    echo 'TPM_PPI_OK: PPI clear request submitted (clear happens on next reboot)'; "
            "  else "
            "    echo 'ERROR: PPI interface not available'; exit 1; "
            "  fi; "
            "fi"
        )

        click.echo(f"[{node.hostname}] Clearing TPM on {node.os_ip}...")
        success, stdout, stderr = run_ssh(node.os_ip, cmd)

        if success and ("TPM_CLEAR_OK" in stdout or "TPM_PPI_OK" in stdout):
            method = "lockout hierarchy" if "TPM_CLEAR_OK" in stdout else "PPI (reboot required)"
            return {
                "node": node.hostname,
                "success": True,
                "data": {"message": f"TPM cleared on {node.hostname} via {method}", "output": stdout.strip()},
            }
        else:
            return {
                "node": node.hostname,
                "success": False,
                "error": f"TPM clear failed: {stdout.strip()} {stderr.strip()}",
            }

    run_on_nodes_ssh(nctx, _op, label="tpm-clear")


@click.command()
@pass_context
def tpm_status(nctx):
    """Check TPM 2.0 status on rescue node(s)."""

    def _op(node):
        if not node.os_ip:
            return {"node": node.hostname, "success": False, "error": "No os_ip configured"}

        cmd = (
            "echo '=== TPM Device ==='; "
            "ls -la /dev/tpm* 2>/dev/null || echo 'No TPM device found'; "
            "echo ''; "
            "echo '=== TPM Properties ==='; "
            "tpm2_getcap properties-fixed 2>&1 | grep -A2 -E 'TPM2_PT_MANUFACTURER|TPM2_PT_FIRMWARE|TPM2_PT_FAMILY|TPM2_PT_VENDOR_STRING|TPM2_PT_REVISION' || echo 'tpm2_getcap failed'; "
            "echo ''; "
            "echo '=== PCR Values (bank SHA256) ==='; "
            "tpm2_pcrread sha256 2>&1 | head -20 || echo 'tpm2_pcrread failed'; "
            "echo ''; "
            "echo '=== PPI Interface ==='; "
            "cat /sys/class/tpm/tpm0/ppi/request 2>/dev/null || echo 'PPI not available'"
        )

        success, stdout, stderr = run_ssh(node.os_ip, cmd)
        if success:
            return {"node": node.hostname, "success": True, "data": {"output": stdout.strip()}}
        else:
            return {"node": node.hostname, "success": False, "error": f"TPM status check failed: {stderr.strip()}"}

    run_on_nodes_ssh(nctx, _op, label="tpm-status")
