"""SSH helpers for remote command execution."""

import os
import subprocess

# SSH options for connecting to managed nodes
SSH_OPTS = [
    "-o",
    "StrictHostKeyChecking=no",
    "-o",
    "UserKnownHostsFile=/dev/null",
    "-o",
    "ConnectTimeout=5",
    "-o",
    "LogLevel=ERROR",
]

# Lazy-configured values from cluster config
_ssh_key = None
_provisioning_server = None
_configured_for = None


def _ensure_configured(config_dir=None):
    """Lazy-load SSH key and provisioning server from cluster config."""
    global _ssh_key, _provisioning_server, _configured_for
    cache_key = config_dir or "__default__"
    if _configured_for == cache_key:
        return
    _configured_for = cache_key
    _ssh_key = os.path.expanduser("~/.ssh/sysadmin_automation_key")
    _provisioning_server = "10.10.1.1"
    try:
        from sddc.config import load_cluster_config

        config = load_cluster_config(config_dir)
        key = config.get("credentials", {}).get("ssh_key")
        if key:
            _ssh_key = os.path.expanduser(key)
        server = config.get("provisioning", {}).get("server")
        if not server:
            server = config.get("cluster", {}).get("gateway")
        if server:
            _provisioning_server = server
    except Exception:
        pass  # Use defaults


def get_ssh_key(config_dir=None):
    """Get the SSH key path, loading from config if needed."""
    _ensure_configured(config_dir)
    return _ssh_key


def get_provisioning_server(config_dir=None):
    """Get the provisioning server IP, loading from config if needed."""
    _ensure_configured(config_dir)
    return _provisioning_server


def ssh_cmd(node_ip, command, config_dir=None):
    """Build SSH command list for a node."""
    return [
        "ssh",
        *SSH_OPTS,
        "-i",
        get_ssh_key(config_dir),
        f"root@{node_ip}",
        command,
    ]


def run_ssh(node_ip, command, timeout=300, config_dir=None):
    """Run an SSH command on a node and return (success, stdout, stderr)."""
    cmd = ssh_cmd(node_ip, command, config_dir=config_dir)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return result.returncode == 0, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return False, "", "SSH command timed out"
    except Exception as e:
        return False, "", str(e)


def scp_from(node_ip, remote_path, local_path, timeout=60, config_dir=None):
    """SCP a file from a remote node to local. Returns (success, stderr)."""
    cmd = [
        "scp",
        *SSH_OPTS,
        "-i",
        get_ssh_key(config_dir),
        f"root@{node_ip}:{remote_path}",
        local_path,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return result.returncode == 0, result.stderr.strip()
    except Exception as e:
        return False, str(e)


def scp_to(local_path, node_ip, remote_path, timeout=60, config_dir=None):
    """SCP a file from local to a remote node. Returns (success, stderr)."""
    cmd = [
        "scp",
        *SSH_OPTS,
        "-i",
        get_ssh_key(config_dir),
        local_path,
        f"root@{node_ip}:{remote_path}",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return result.returncode == 0, result.stderr.strip()
    except Exception as e:
        return False, str(e)
