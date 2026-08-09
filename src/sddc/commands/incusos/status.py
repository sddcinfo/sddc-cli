"""incusos node-state commands: status, add-remote, console-log, download-recovery-keys."""

import json
import os
import subprocess
import tempfile
import time
from datetime import UTC, datetime

import click

from sddc.context import pass_context
from sddc.output import SddcError, print_multi_node_results
from sddc.tools.incus import incus_api, incus_cmd

from ._core import (
    RECOVERY_KEYS_DIR,
    RECOVERY_KEYS_FILE,
    _api_port,
    _check_debug_log_for_problems,
    _curl_incus_api,
    _ensure_remote,
    _read_provider_config,
)
from ._group import incusos


@incusos.command()
@pass_context
def status(nctx):
    """Check Incus API status on node(s)."""
    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    results = []
    for node in nctx.nodes:
        if not node.os_ip:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": "No os_ip configured",
                }
            )
            continue

        success, data = _curl_incus_api(node.os_ip)
        if success and isinstance(data, dict):
            metadata = data.get("metadata", {})

            # Fetch OS version from /os/1.0. The API can return
            # `metadata: null` early in boot before all sub-resources
            # are populated - defend against that explicitly so an
            # otherwise-healthy node doesn't raise NoneType.get from
            # the chained get() expression.
            os_version = ""
            os_version_next = ""
            os_success, os_data = _curl_incus_api(node.os_ip, "/os/1.0")
            if os_success and isinstance(os_data, dict):
                metadata_obj = os_data.get("metadata") or {}
                os_env = metadata_obj.get("environment") or {}
                os_version = os_env.get("os_version", "")
                os_version_next = os_env.get("os_version_next", "")

            result_data = {
                "status": "RUNNING",
                "api_version": metadata.get("api_version", "unknown"),
                "api_status": metadata.get("api_status", "unknown"),
                "auth": metadata.get("auth", "unknown"),
                "os_ip": node.os_ip,
                "port": _api_port(),
            }
            if os_version:
                result_data["os_version"] = os_version
            if os_version_next:
                result_data["os_version_next"] = os_version_next

            # Provider + boot-state surface (Phase 1 of the airgap rework
            # - exposes the inputs that 'reconcile-provider' and
            # --require-clean rely on).
            try:
                provider_cfg = _read_provider_config(node.os_ip)
                result_data["provider"] = provider_cfg.get("name", "?")
            except Exception:
                result_data["provider"] = "?"

            from sddc import provider_journal as pj

            pending = pj.read_entry(node.hostname)
            if pending is not None:
                result_data["pending_provider_journal"] = {
                    "operation_id": pending.operation_id,
                    "target": pending.target,
                    "started_age_sec": int(time.time() - pending.created_at),
                    "holder_pid": pending.pid,
                    "holder_host": pending.hostname,
                }

            try:
                # Boot state for issue #1065 visibility - relies on the
                # Incus remote being already added; if not we just omit.
                _, backup_boot, _ = _check_debug_log_for_problems(node.os_hostname or node.hostname)
                result_data["boot_state"] = "backup" if backup_boot else "primary"
            except Exception:
                pass

            results.append(
                {
                    "node": node.hostname,
                    "success": True,
                    "data": result_data,
                }
            )
        else:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": f"Incus API not reachable at {node.os_ip}:{_api_port()}: {data}",
                }
            )

    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)


@incusos.command(name="add-remote")
@click.option("--name", "remote_name", default=None, help="Remote name (default: node's os_hostname).")
@pass_context
def add_remote(nctx, remote_name):
    """Add node(s) as Incus remote(s) to local client."""
    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    results = []
    for node in nctx.nodes:
        if not node.os_ip:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": "No os_ip configured",
                }
            )
            continue

        name = remote_name or node.os_hostname or node.hostname
        url = f"https://{node.os_ip}:{_api_port()}"

        try:
            result = subprocess.run(
                ["incus", "remote", "add", name, url, "--accept-certificate"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode == 0:
                results.append(
                    {
                        "node": node.hostname,
                        "success": True,
                        "data": {
                            "message": f"Remote '{name}' added: {url}",
                            "remote_name": name,
                            "url": url,
                        },
                    }
                )
            else:
                error_msg = result.stderr.strip()
                if "already exists" in error_msg or "exists as" in error_msg:
                    results.append(
                        {
                            "node": node.hostname,
                            "success": True,
                            "data": {
                                "message": f"Remote '{name}' already exists",
                                "remote_name": name,
                                "url": url,
                            },
                        }
                    )
                else:
                    results.append(
                        {
                            "node": node.hostname,
                            "success": False,
                            "error": f"Failed to add remote: {error_msg}",
                        }
                    )
        except FileNotFoundError:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": "incus CLI not found. Install the Incus client.",
                }
            )
            break
        except Exception as e:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": str(e),
                }
            )

    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)


@incusos.command(name="console-log")
@click.option("-n", "--entries", "num_entries", default=100, type=int, help="Number of journal entries to retrieve.")
@click.option("-u", "--unit", "unit_name", default=None, help="Filter by systemd unit (e.g., incus-osd).")
@click.option("-b", "--boot", "boot_num", default=None, type=int, help="Boot number (0=current, 1=previous).")
@click.option("--grep", "grep_pattern", default=None, help="Filter output lines by substring (case-insensitive).")
@pass_context
def console_log(nctx, num_entries, unit_name, boot_num, grep_pattern):
    """Retrieve system journal logs from node(s).

    \b
    Wraps 'incus admin os debug log' to pull journal entries from
    IncusOS nodes. Requires the node to be registered as an Incus
    remote (run 'sddc incusos add-remote' first).

    \b
    Examples:
      sddc --node console-node1 incusos console-log
      sddc --node console-node1 incusos console-log -u incus-osd -n 50
      sddc --node console-node1 incusos console-log --grep problematic
    """
    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    results = []
    for node in nctx.nodes:
        hostname = node.os_hostname or node.hostname
        ip = node.os_ip

        if not ip:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": "No os_ip configured",
                }
            )
            continue

        remote_name = hostname
        _ensure_remote(remote_name, ip)

        # Build CLI args
        args = ["admin", "os", "debug", "log", f"{remote_name}:"]
        args.extend(["-n", str(num_entries)])
        if unit_name:
            args.extend(["-u", unit_name])
        if boot_num is not None:
            args.extend(["-b", str(boot_num)])

        ok, stdout, stderr = incus_cmd(args, timeout=30)
        if not ok:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": f"Failed to get logs: {stderr.strip()}",
                }
            )
            continue

        lines = stdout.strip().split("\n") if stdout.strip() else []
        if grep_pattern:
            pattern_lower = grep_pattern.lower()
            lines = [line for line in lines if pattern_lower in line.lower()]

        click.echo(f"\n{'=' * 60}")
        click.echo(f"[{hostname}] Journal log ({len(lines)} lines)")
        click.echo(f"{'=' * 60}")
        for line in lines:
            click.echo(line)

        results.append(
            {
                "node": node.hostname,
                "success": True,
                "data": {
                    "lines": len(lines),
                    "unit": unit_name or "(all)",
                },
            }
        )

    if nctx.json_mode:
        print_multi_node_results(results, json_mode=True)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)


@incusos.command(name="download-recovery-keys")
@pass_context
def download_recovery_keys(nctx):
    """Download encryption recovery keys from node(s).

    \b
    Retrieves encryption recovery keys and pool recovery keys from
    the IncusOS security API on each node. Saves to:
      ~/.config/sddc-cli/recovery-keys.json (mode 0600)

    \b
    If the file already exists, existing entries are preserved and
    updated/added for the targeted nodes. Uses atomic write (temp
    file + rename) to prevent partial writes.
    """
    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    existing = {}
    if os.path.exists(RECOVERY_KEYS_FILE):
        try:
            with open(RECOVERY_KEYS_FILE) as f:
                existing = json.load(f)
        except json.JSONDecodeError, OSError:
            click.echo(f"Warning: could not read existing {RECOVERY_KEYS_FILE}, starting fresh")

    nodes_data = existing.get("nodes", {})
    results = []

    for node in nctx.nodes:
        hostname = node.os_hostname or node.hostname
        ip = node.os_ip

        if not ip:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": "No os_ip configured",
                }
            )
            continue

        security = incus_api(ip, "/os/1.0/system/security")
        if security is None:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": f"Cannot reach security API at {ip}:8443",
                }
            )
            continue

        meta = security.get("metadata", {})
        config = meta.get("config", {})
        state = meta.get("state", {})

        enc_keys = config.get("encryption_recovery_keys", [])
        pool_keys = state.get("pool_recovery_keys", {})
        encrypted_vols = state.get("encrypted_volumes", [])

        nodes_data[hostname] = {
            "os_ip": ip,
            "encryption_recovery_keys": enc_keys,
            "pool_recovery_keys": pool_keys,
            "encrypted_volumes": encrypted_vols,
        }

        vol_summary = ", ".join(f"{v['volume']}={v['state']}" for v in encrypted_vols) if encrypted_vols else "none"

        results.append(
            {
                "node": node.hostname,
                "success": True,
                "data": {
                    "hostname": hostname,
                    "encryption_keys": len(enc_keys),
                    "pool_keys": len(pool_keys),
                    "volumes": vol_summary,
                },
            }
        )

    # Atomic save
    if any(r["success"] for r in results):
        output = {
            "retrieved_at": datetime.now(UTC).isoformat(),
            "nodes": nodes_data,
        }
        os.makedirs(RECOVERY_KEYS_DIR, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=RECOVERY_KEYS_DIR, prefix="recovery-keys-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(output, f, indent=2)
                f.write("\n")
            os.chmod(tmp_path, 0o600)
            os.rename(tmp_path, RECOVERY_KEYS_FILE)
            click.echo(f"\nSaved to {RECOVERY_KEYS_FILE} (mode 0600)")
            click.echo(f"Total nodes in file: {len(nodes_data)}")
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise

    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)
