"""TrueNAS SSH client for remote management via midclt and system commands."""

import json
import re
import shlex
import subprocess
import urllib.error
import urllib.request

from sddc.config import load_truenas_config


class TrueNASError(Exception):
    """Error communicating with TrueNAS."""


class TrueNASClient:
    """SSH-based client for TrueNAS management.

    Uses the configured ssh_user with the default SSH key (ssh-agent or ~/.ssh/id_*).
    """

    SSH_OPTS = [
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "LogLevel=ERROR",
    ]

    def __init__(self, host, ssh_user, ip=None, tailscale_ip=None):
        self.host = host
        self.ssh_user = ssh_user
        self.ip = ip
        self.tailscale_ip = tailscale_ip
        self.target = f"{ssh_user}@{host}"

    def run(self, cmd, timeout=60):
        """Run a command on TrueNAS via SSH.

        Returns (success, stdout, stderr).
        """
        full_cmd = ["ssh", *self.SSH_OPTS, self.target, cmd]
        try:
            result = subprocess.run(
                full_cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            return result.returncode == 0, result.stdout, result.stderr
        except subprocess.TimeoutExpired:
            return False, "", "SSH command timed out"
        except Exception as e:
            return False, "", str(e)

    def run_or_raise(self, cmd, timeout=60):
        """Run a command, raising TrueNASError on failure."""
        ok, stdout, stderr = self.run(cmd, timeout=timeout)
        if not ok:
            raise TrueNASError(f"Command failed: {cmd}\n{stderr}")
        return stdout

    def midclt(self, method, *args, job=False):
        """Call a TrueNAS midclt API method and return parsed JSON.

        Args:
            method: API method name (e.g. "app.query")
            *args: Positional arguments (dicts/lists serialized as JSON)
            job: If True, pass -j to wait for long-running jobs to complete
        """
        parts = ["midclt", "call"]
        if job:
            parts.append("-j")
        parts.append(shlex.quote(method))
        for arg in args:
            if isinstance(arg, (dict, list)):
                parts.append(shlex.quote(json.dumps(arg)))
            else:
                parts.append(shlex.quote(str(arg)))
        cmd = " ".join(parts)
        stdout = self.run_or_raise(cmd, timeout=120)
        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            return stdout.strip()

    def zfs_list(self, dataset=None, props=None):
        """List ZFS datasets with optional property selection.

        Returns list of dicts with requested properties.
        """
        prop_str = props or "name,used,avail,refer,mountpoint,compression,compressratio"
        cmd = f"zfs list -H -o {prop_str}"
        if dataset:
            cmd += f" -r {dataset}"
        stdout = self.run_or_raise(cmd)
        headers = [p.strip() for p in prop_str.split(",")]
        results = []
        for line in stdout.strip().split("\n"):
            if not line.strip():
                continue
            fields = line.split("\t")
            row = {}
            for i, h in enumerate(headers):
                row[h] = fields[i] if i < len(fields) else ""
            results.append(row)
        return results

    def zpool_list(self):
        """Get ZFS pool summary info.

        Returns list of dicts with pool properties.
        """
        cmd = "zpool list -H -o name,size,alloc,free,frag,cap,health"
        stdout = self.run_or_raise(cmd)
        headers = ["name", "size", "alloc", "free", "frag", "cap", "health"]
        results = []
        for line in stdout.strip().split("\n"):
            if not line.strip():
                continue
            fields = line.split("\t")
            row = {}
            for i, h in enumerate(headers):
                row[h] = fields[i] if i < len(fields) else ""
            results.append(row)
        return results

    def zpool_status(self, pool=None):
        """Get detailed pool health status."""
        cmd = "zpool status"
        if pool:
            cmd += f" {pool}"
        return self.run_or_raise(cmd)

    # -- midclt convenience methods --

    def pool_dataset_update(self, dataset, props):
        """Update ZFS dataset properties via midclt pool.dataset.update.

        Args:
            dataset: Full dataset name (e.g. "hdd/immich-production/data")
            props: Dict of properties (e.g. {"recordsize": "1M", "compression": "OFF"})

        Returns parsed API response dict.
        """
        return self.midclt("pool.dataset.update", dataset, props)

    def filesystem_setperm(self, path, uid=None, gid=None, mode="755", recursive=False):
        """Set filesystem permissions via midclt."""
        payload = {"path": path, "mode": mode}
        if uid is not None:
            payload["uid"] = uid
        if gid is not None:
            payload["gid"] = gid
        if recursive:
            payload["options"] = {"recursive": True, "traverse": False}
        return self.midclt("filesystem.setperm", payload, job=True)

    def _open_docker_path(self, path):
        """Set permissions on Docker container path chain so truenas_admin can read.

        Docker stores container data under /mnt/.ix-apps/docker/ which is
        root-only. We use midclt filesystem.setperm (runs via middleware as
        root) to make parent dirs traversable and the target file readable.
        All setperm calls use -j to wait for completion.
        """

        def _setperm_cmd(p, mode="755"):
            payload = json.dumps({"path": p, "mode": mode})
            return f"midclt call -j filesystem.setperm '{payload}' >/dev/null 2>&1"

        docker_base = "/mnt/.ix-apps/docker"
        containers_dir = docker_base + "/containers"
        parts = [
            _setperm_cmd(docker_base),
            _setperm_cmd(containers_dir),
        ]
        # Container dir (parent of the target file)
        parent = path.rsplit("/", 1)[0]
        if parent != containers_dir:
            parts.append(_setperm_cmd(parent))
        # Target file itself
        parts.append(_setperm_cmd(path, mode="644"))

        cmd = " && ".join(parts)
        ok, _, stderr = self.run(cmd, timeout=60)
        if not ok:
            raise TrueNASError(f"Failed to open Docker path: {stderr}")

    def container_env(self, container_id):
        """Read a Docker container's environment from config.v2.json.

        Returns list of 'KEY=VALUE' strings, or empty list on failure.
        """
        base = f"/mnt/.ix-apps/docker/containers/{container_id}"
        config_path = f"{base}/config.v2.json"
        try:
            self._open_docker_path(config_path)
        except TrueNASError:
            pass
        ok, stdout, _ = self.run(f"cat {config_path}", timeout=15)
        if not ok:
            return []
        try:
            return json.loads(stdout).get("Config", {}).get("Env", [])
        except json.JSONDecodeError, KeyError:
            return []

    def container_log_lines(self, container_id, lines=50):
        """Read last N lines from a Docker container's JSON log.

        Returns list of cleaned log strings.
        """
        base = f"/mnt/.ix-apps/docker/containers/{container_id}"
        log_path = f"{base}/{container_id}-json.log"
        try:
            self._open_docker_path(log_path)
        except TrueNASError:
            pass
        ok, stdout, _ = self.run(f"tail -{lines} {log_path}", timeout=30)
        if not ok:
            return []
        parsed = []
        for raw in stdout.strip().split("\n"):
            try:
                entry = json.loads(raw)
                msg = re.sub(r"\x1b\[[0-9;]*m", "", entry.get("log", "")).rstrip()
                if msg:
                    parsed.append(msg)
            except json.JSONDecodeError, KeyError:
                if raw.strip():
                    parsed.append(raw.rstrip())
        return parsed


class ImmichClient:
    """HTTP client for the Immich REST API."""

    def __init__(self, url, api_key):
        self.url = url.rstrip("/")
        self.api_key = api_key

    def get(self, path):
        headers = {"x-api-key": self.api_key}
        req = urllib.request.Request(f"{self.url}{path}", headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())

    def put(self, path, data):
        headers = {"x-api-key": self.api_key, "Content-Type": "application/json"}
        body = json.dumps(data).encode()
        req = urllib.request.Request(f"{self.url}{path}", data=body, headers=headers, method="PUT")
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())

    def post(self, path, data):
        headers = {"x-api-key": self.api_key, "Content-Type": "application/json"}
        body = json.dumps(data).encode()
        req = urllib.request.Request(f"{self.url}{path}", data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())

    def server_version(self):
        v = self.get("/api/server/version")
        return f"v{v['major']}.{v['minor']}.{v['patch']}"

    def server_stats(self):
        return self.get("/api/server/statistics")

    def system_config(self):
        return self.get("/api/system-config")

    def set_system_config(self, config):
        return self.put("/api/system-config", config)

    def jobs(self):
        return self.get("/api/jobs")

    def job_command(self, job_name, command, force=False):
        return self.put(f"/api/jobs/{job_name}", {"command": command, "force": force})


def get_truenas_client(config_dir=None):
    """Create a TrueNASClient from config/truenas.json."""
    cfg = load_truenas_config(config_dir)
    return TrueNASClient(
        host=cfg["host"],
        ssh_user=cfg["ssh_user"],
        ip=cfg.get("ip"),
        tailscale_ip=cfg.get("tailscale_ip"),
    )


def get_immich_client(config_dir=None):
    """Create an ImmichClient from config/truenas.json.

    Looks for immich_url and immich_api_key in the config.
    Falls back to env vars IMMICH_URL / IMMICH_API_KEY.
    """
    import os

    cfg = load_truenas_config(config_dir)
    url = cfg.get("immich_url") or os.environ.get("IMMICH_URL", "")
    key = cfg.get("immich_api_key") or os.environ.get("IMMICH_API_KEY", "")
    if not url or not key:
        raise TrueNASError(
            "Set immich_url and immich_api_key in config/truenas.json or IMMICH_URL / IMMICH_API_KEY env vars"
        )
    return ImmichClient(url, key)
