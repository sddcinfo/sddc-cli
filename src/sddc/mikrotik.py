"""MikroTik RouterOS client for switch management via API and SSH."""

import os
from datetime import datetime


class MikroTikError(Exception):
    """Error communicating with MikroTik device."""


class MikroTikClient:
    """Client for MikroTik switch management.

    Uses RouterOS API (librouteros) for configuration queries and changes,
    and SSH (netmiko) for backup exports.

    Config is read from environment variables:
        MIKROTIK_HOST       - switch IP/hostname (default: 10.10.1.3)
        MIKROTIK_USERNAME   - API/SSH username (default: admin)
        MIKROTIK_PASSWORD   - API/SSH password (required)
        MIKROTIK_API_PORT   - RouterOS API port (default: 8728)
        MIKROTIK_SSH_PORT   - SSH port (default: 22)
    """

    def __init__(self, host=None, username=None, password=None, api_port=None, ssh_port=None):
        self.host = host or os.environ.get("MIKROTIK_HOST", "10.10.1.3")
        self.username = username or os.environ.get("MIKROTIK_USERNAME", "admin")
        self.password = password or os.environ.get("MIKROTIK_PASSWORD", "")
        self.api_port = int(api_port or os.environ.get("MIKROTIK_API_PORT", "8728"))
        self.ssh_port = int(ssh_port or os.environ.get("MIKROTIK_SSH_PORT", "22"))

        if not self.password:
            from sddc.creds import get_credential

            self.password = get_credential("MIKROTIK_PASSWORD") or ""

        if not self.password:
            raise MikroTikError(
                "MIKROTIK_PASSWORD is required. Set with 'sddc creds set' or MIKROTIK_PASSWORD env var."
            )

    # ── RouterOS API ──────────────────────────────────────────────────────

    def _api(self):
        """Get a RouterOS API connection (librouteros)."""
        try:
            from librouteros import connect  # type: ignore[import-untyped]
        except ImportError:
            raise MikroTikError("librouteros is not installed. Install it with: pip install librouteros")

        try:
            return connect(
                username=self.username,
                password=self.password,
                host=self.host,
                port=self.api_port,
            )
        except Exception as e:
            raise MikroTikError(f"API connection to {self.host}:{self.api_port} failed: {e}")

    def get_system_info(self):
        """Get system identity and resource information.

        Returns dict with identity, board, version, cpu, memory, uptime.
        """
        api = self._api()
        try:
            resource = list(api.path("system", "resource"))[0]
            identity = list(api.path("system", "identity"))[0]
        except Exception as e:
            raise MikroTikError(f"Failed to query system info: {e}")

        return {
            "identity": identity.get("name", "unknown"),
            "board_name": resource.get("board-name", "unknown"),
            "version": resource.get("version", "unknown"),
            "architecture": resource.get("architecture-name", "unknown"),
            "cpu": resource.get("cpu", "unknown"),
            "cpu_count": resource.get("cpu-count", "unknown"),
            "total_memory": resource.get("total-memory", "unknown"),
            "free_memory": resource.get("free-memory", "unknown"),
            "uptime": resource.get("uptime", "unknown"),
        }

    def get_interfaces(self):
        """Get all network interfaces with status and MTU.

        Returns list of dicts with name, type, running, mtu, l2mtu, comment.
        """
        api = self._api()
        try:
            interfaces = list(api.path("interface"))
        except Exception as e:
            raise MikroTikError(f"Failed to query interfaces: {e}")

        result = []
        for iface in interfaces:
            result.append(
                {
                    "name": iface.get("name", "unknown"),
                    "type": iface.get("type", "unknown"),
                    "running": bool(iface.get("running")),
                    "disabled": bool(iface.get("disabled")),
                    "mtu": iface.get("mtu", "unknown"),
                    "l2mtu": iface.get("l2mtu", "unknown"),
                    "comment": iface.get("comment", ""),
                }
            )
        return result

    def get_bridge_config(self):
        """Get bridge configuration.

        Returns list of dicts with bridge name, mtu, and running status.
        """
        api = self._api()
        try:
            bridges = list(api.path("interface", "bridge"))
        except Exception as e:
            raise MikroTikError(f"Failed to query bridge config: {e}")

        result = []
        for bridge in bridges:
            result.append(
                {
                    "name": bridge.get("name", "unknown"),
                    "mtu": bridge.get("mtu", "unknown"),
                    "running": bool(bridge.get("running")),
                }
            )
        return result

    def configure_jumbo_frames(self, storage_mtu=9000, storage_l2mtu=9100, mgmt_mtu=1500, mgmt_l2mtu=1500):
        """Configure jumbo frames on SFP+ interfaces and standard MTU on ether.

        Sets MTU/L2MTU on all SFP+ interfaces to storage values and on
        ether interfaces to management values.

        Returns dict with lists of configured interface names.
        """
        api = self._api()
        try:
            interfaces = list(api.path("interface"))
        except Exception as e:
            raise MikroTikError(f"Failed to query interfaces: {e}")

        sfp_configured = []
        ether_configured = []
        errors = []

        # Configure SFP+ interfaces for jumbo frames
        sfp_interfaces = [iface for iface in interfaces if "sfp" in iface.get("name", "").lower()]
        for iface in sfp_interfaces:
            name = iface.get("name")
            try:
                api.path("interface").update(
                    **{".id": iface[".id"], "mtu": str(storage_mtu), "l2mtu": str(storage_l2mtu)}
                )
                api.path("interface").update(
                    **{".id": iface[".id"], "comment": f"{name} - 10Gbps Storage (Jumbo Frames)"}
                )
                sfp_configured.append(name)
            except Exception as e:
                errors.append(f"{name}: {e}")

        # Configure ether interfaces for management
        ether_interfaces = [iface for iface in interfaces if iface.get("name", "").startswith("ether")]
        for iface in ether_interfaces:
            name = iface.get("name")
            try:
                api.path("interface").update(**{".id": iface[".id"], "mtu": str(mgmt_mtu), "l2mtu": str(mgmt_l2mtu)})
                api.path("interface").update(**{".id": iface[".id"], "comment": f"{name} - Management Network"})
                ether_configured.append(name)
            except Exception as e:
                errors.append(f"{name}: {e}")

        result = {
            "sfp_configured": sfp_configured,
            "ether_configured": ether_configured,
        }
        if errors:
            result["errors"] = errors
        return result

    def enable_snmp_v3(self, username, auth_pass, priv_pass, addresses="10.10.1.0/24"):
        """Enable SNMPv3 (SHA auth + AES priv) with a source allowlist.

        Idempotent: re-running updates the existing v3 community in
        place (rotation = re-run with new passphrases). v2c is never
        enabled. ``addresses`` restricts which sources may query the
        switch so SNMP is not world-readable.
        """
        api = self._api()
        try:
            # /snmp is a single settings menu - set via the raw command.
            tuple(
                api(
                    "/snmp/set",
                    **{
                        "enabled": "yes",
                        "contact": "sddc-monitoring",
                        "location": "sddc-lab",
                        "trap-version": "3",
                    },
                )
            )
            fields = {
                "name": username,
                "security": "private",
                "authentication-protocol": "SHA1",
                "authentication-password": auth_pass,
                "encryption-protocol": "AES",
                "encryption-password": priv_pass,
                "addresses": addresses,
                "read-access": "yes",
                "write-access": "no",
            }
            existing = [c for c in api.path("snmp", "community") if c.get("name") == username]
            community = api.path("snmp", "community")
            if existing:
                community.update(**{".id": existing[0][".id"], **fields})
            else:
                community.add(**fields)
        except Exception as e:
            raise MikroTikError(f"Failed to enable SNMPv3: {e}")
        return {"username": username, "addresses": addresses, "version": 3}

    def verify_config(self, expected_storage_mtu=None, expected_mgmt_mtu=None):
        """Verify MTU configuration on all interfaces.

        Returns list of interface dicts with name, type, mtu, l2mtu,
        running status, comment, and an 'ok' flag indicating whether
        the MTU is correct for the interface type.
        """
        if expected_storage_mtu is None or expected_mgmt_mtu is None:
            try:
                from sddc.config import load_cluster_config

                config = load_cluster_config()
                networks = config.get("networks", {})
                if expected_storage_mtu is None:
                    expected_storage_mtu = networks.get("storage", {}).get("mtu", 9000)
                if expected_mgmt_mtu is None:
                    expected_mgmt_mtu = networks.get("management", {}).get("mtu", 1500)
            except Exception:
                expected_storage_mtu = expected_storage_mtu or 9000
                expected_mgmt_mtu = expected_mgmt_mtu or 1500

        interfaces = self.get_interfaces()
        result = []
        for iface in interfaces:
            name = iface["name"]
            mtu = iface["mtu"]
            is_sfp = "sfp" in name.lower()
            is_ether = name.startswith("ether")

            if is_sfp:
                ok = mtu == expected_storage_mtu
                expected = expected_storage_mtu
            elif is_ether:
                ok = mtu == expected_mgmt_mtu
                expected = expected_mgmt_mtu
            else:
                ok = True
                expected = mtu

            result.append(
                {
                    "name": name,
                    "type": iface["type"],
                    "mtu": mtu,
                    "l2mtu": iface["l2mtu"],
                    "running": iface["running"],
                    "comment": iface["comment"],
                    "expected_mtu": expected,
                    "ok": ok,
                }
            )
        return result

    # ── SSH backup ────────────────────────────────────────────────────────

    def create_backup(self, output_dir="."):
        """Create configuration backup via SSH export.

        Connects via netmiko and runs '/export verbose' to get a full
        RouterOS script export.

        Args:
            output_dir: Directory to save the backup file.

        Returns dict with path and size of the backup file.
        """
        try:
            from netmiko import ConnectHandler  # type: ignore[import-untyped]
        except ImportError:
            raise MikroTikError("netmiko is not installed. Install it with: pip install netmiko")

        os.makedirs(output_dir, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"mikrotik_backup_{self.host}_{timestamp}.rsc"
        filepath = os.path.join(output_dir, filename)

        device = {
            "device_type": "mikrotik_routeros",
            "host": self.host,
            "username": self.username,
            "password": self.password,
            "port": self.ssh_port,
            "timeout": 30,
        }

        try:
            conn = ConnectHandler(**device)
            config = conn.send_command("/export verbose", expect_string=">")
            conn.disconnect()
        except Exception as e:
            raise MikroTikError(f"SSH backup failed: {e}")

        with open(filepath, "w") as f:
            f.write(config)

        return {
            "path": filepath,
            "filename": filename,
            "size_bytes": os.path.getsize(filepath),
        }


def get_mikrotik_client(config_dir=None):
    """Create a MikroTikClient from config and environment variables.

    Config priority: explicit param > env var > cluster-config.json > hardcoded default.
    Required: MIKROTIK_PASSWORD (env var or age store).
    """
    try:
        from sddc.config import load_cluster_config

        config = load_cluster_config(config_dir)
        mt = config.get("mikrotik", {})
    except Exception:
        mt = {}

    return MikroTikClient(
        host=os.environ.get("MIKROTIK_HOST") or mt.get("host"),
        username=os.environ.get("MIKROTIK_USERNAME") or mt.get("username"),
        api_port=os.environ.get("MIKROTIK_API_PORT") or mt.get("api_port"),
        ssh_port=os.environ.get("MIKROTIK_SSH_PORT") or mt.get("ssh_port"),
    )
