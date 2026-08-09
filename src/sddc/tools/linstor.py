"""Linstor CLI wrapper + storage-state inspection primitives.

Stable tool-layer surface for sddc.commands.linstor and blueprint plugins
under sddc.blueprint.plugins.storage_linstor.
"""

import json
import subprocess

from sddc.tools.incus import incus_api


def build_wipe_plan(nodes, zfs_pool: str) -> tuple[list[dict], list]:
    """Inspect every node's storage state and return a plan + skip-list.

    Returns (plan, ready_nodes) where:
        plan         - list of {node, os_ip, drives: [{id, size_gb, warning?}]}
        ready_nodes  - subset of nodes whose pool is already prepared
                       (skipped from wipe).
    """
    plan: list[dict] = []
    ready: list = []
    for node in nodes:
        r = incus_api(node.os_ip, "/os/1.0/system/storage")
        if not r:
            plan.append(
                {
                    "node": node.os_hostname,
                    "os_ip": node.os_ip,
                    "drives": [],
                    "error": "Cannot reach storage API",
                }
            )
            continue
        state = r.get("metadata", {}).get("state", {})
        pools = state.get("pools", [])
        nvme_pool = next((p for p in pools if p["name"] == zfs_pool), None)
        if nvme_pool:
            vols = nvme_pool.get("volumes", [])
            if any(v.get("use") == "linstor" for v in vols):
                ready.append(node)
                continue

        drives = state.get("drives", [])
        nvme_drives = []
        for d in drives:
            if d.get("bus") != "nvme" or d.get("member_pool"):
                continue
            warning = None
            sigs = d.get("filesystem_signatures") or d.get("signatures") or []
            mounted = d.get("mounted") or d.get("mount_point")
            if sigs:
                warning = f"existing signatures: {sigs}"
            elif mounted:
                warning = f"mounted at {mounted}"
            size_gb = d.get("size_bytes", 0) / (1024**3) if d.get("size_bytes") else 0
            nvme_drives.append({"id": d["id"], "size_gb": size_gb, "warning": warning})
        plan.append({"node": node.os_hostname, "os_ip": node.os_ip, "drives": nvme_drives})
    return plan, ready


def linstor_cmd(args, description="", check=True, timeout=60):
    """Run a linstor CLI command. Returns (success, stdout, stderr)."""
    cmd = ["linstor"] + args
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return result.returncode == 0, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return False, "", f"Command timed out after {timeout}s"
    except FileNotFoundError:
        return False, "", "linstor CLI not found"
    except Exception as e:
        return False, "", str(e)


def linstor_json(args, timeout=60):
    """Run a linstor CLI command with JSON output. Returns (success, parsed_data, stderr)."""
    cmd = ["linstor", "-m"] + args
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if result.returncode == 0 and result.stdout.strip():
            return True, json.loads(result.stdout), result.stderr
        return False, None, result.stderr
    except json.JSONDecodeError as e:
        return False, None, f"Invalid JSON: {e}"
    except subprocess.TimeoutExpired:
        return False, None, f"Command timed out after {timeout}s"
    except FileNotFoundError:
        return False, None, "linstor CLI not found"
    except Exception as e:
        return False, None, str(e)
