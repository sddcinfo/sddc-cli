"""Pure Talos helpers shared across the command submodules.

No ``@click.command`` definitions live here - only role detection,
MAC derivation, dnsmasq reservation writing, the factory.talos.dev
schematic POST, and small config accessors. Command modules import
these; this module never imports the command modules, so there is no
import cycle.
"""

import subprocess
import urllib.request
from pathlib import Path

import click

from sddc.output import SddcError


def _etcd_running(service_stdout: str) -> bool:
    """True iff `talosctl service etcd` shows STATE=Running, HEALTH=OK.

    A substring check for "Running" is a trap: an un-bootstrapped etcd
    sits in STATE=Preparing with LAST EVENT="Running pre state" - the
    word "Running" appears but etcd is NOT up. Parse the etcd data row's
    STATE+HEALTH columns instead (NODE SERVICE STATE HEALTH ...).
    """
    for line in service_stdout.splitlines():
        parts = line.split()
        if "etcd" in parts and "SERVICE" not in parts:
            i = parts.index("etcd")
            state = parts[i + 1] if len(parts) > i + 1 else ""
            health = parts[i + 2] if len(parts) > i + 2 else ""
            return state == "Running" and health == "OK"
    return False


def control_plane_names(config: dict) -> set[str]:
    """The set of control-plane VM names, derived from config membership.

    Role MUST NOT be inferred from a name prefix: dap-staging's CP VMs
    are ``k8s-dap-control-*``, which a ``startswith("k8s-control")``
    check misclassifies as workers - they then get a worker config
    (no CA), apid can't sign certs, and the node deadlocks pre-bootstrap
    dialing trustd at the VIP.
    """
    return {vm["name"] for vm in config.get("vms", {}).get("control_plane", [])}


def _host_pingable(ip: str) -> bool:
    """True if the host answers a single ICMP echo (2s timeout)."""
    return (
        subprocess.run(
            ["ping", "-c", "1", "-W", "2", ip],
            capture_output=True,
            timeout=5,
        ).returncode
        == 0
    )


def _talos_factory_schematic_id(schematic: dict) -> str:
    """POST a schematic dict to factory.talos.dev and return its ID.

    factory.talos.dev hashes the schematic body and returns a stable ID
    (sha256-based). The same schematic always gets the same ID, so this
    is safe to re-run - no charge, no rate-limit pain in practice.

    The factory.talos.dev API expects the schematic in this shape:

        customization:
          systemExtensions:
            officialExtensions:
              - siderolabs/drbd

    Our cluster-config carries the FULL image ref (e.g.
    ``ghcr.io/siderolabs/drbd:9.3.1-v1.13.0``) so seed-mirror's
    ``docker pull`` works against ghcr directly. For the factory POST
    we strip ``ghcr.io/`` and the ``:tag`` suffix down to the
    ``siderolabs/drbd`` form the factory expects - it picks the right
    version per Talos release internally.
    """
    import json as _json

    def _factory_ext(ref: str) -> str:
        ref = ref.split("/", 1)[1] if ref.startswith("ghcr.io/") else ref
        return ref.split(":", 1)[0]

    body = _json.dumps(
        {
            "customization": {
                "systemExtensions": {
                    "officialExtensions": [_factory_ext(e) for e in (schematic.get("extensions") or [])],
                },
                "extraKernelArgs": list(schematic.get("extra_kernel_args") or []),
            },
            "overlay": (schematic.get("overlays") or [None])[0] or {},
        }
    ).encode()
    req = urllib.request.Request(
        "https://factory.talos.dev/schematics",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = _json.loads(resp.read().decode())
    sid = data.get("id")
    if not sid:
        raise SddcError(f"factory.talos.dev returned no schematic id: {data}")
    return sid


def _vm_mac(vm_ip: str) -> str:
    """Derive a deterministic MAC from a VM's static IP.

    Uses the QEMU/KVM-reserved 52:54:00 OUI plus the last three IPv4
    octets, padded into the lower 24 bits. This gives a stable bijection
    between IP and MAC so dnsmasq DHCP reservations can be pre-installed
    before the VM ever boots - no lease-file scraping required.
    """
    octets = vm_ip.split(".")
    if len(octets) != 4:
        raise SddcError(f"Invalid IPv4 address: {vm_ip!r}")
    a, b, c = (int(octets[1]), int(octets[2]), int(octets[3]))
    # 52:54:00 is the locally-administered KVM prefix.
    return f"52:54:00:{a:02x}:{b:02x}:{c:02x}"


def _purge_stale_vm_leases(macs: list[str]) -> None:
    """Remove any dynamic-pool leases for the given MACs and bounce
    dnsmasq, so the next DHCPDISCOVER falls back to our reservation.

    Why: dnsmasq honours `dhcp-host` reservations on the FIRST lease
    request from a MAC, but if that MAC already has a dynamic lease
    in /var/lib/misc/dnsmasq.leases (from a prior boot) it sticks
    with that IP until the dynamic lease expires. Talos VMs don't
    renew quickly, so without a purge the VMs keep their old random
    IPs forever.
    """
    if not macs:
        return
    # Route through the MAC-validating root helper that the 'common' ansible
    # role installs and pins in sudoers. The old path passed a whole sed
    # program through a `sed -i -e *` sudoers wildcard, which is a root
    # escalation (GNU sed's `e` command executes shell).
    rc = subprocess.run(
        ["sudo", "-n", "/usr/local/sbin/sddc-purge-leases", *macs],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if rc.returncode != 0:
        click.echo(f"  WARNING: could not purge stale VM leases: {rc.stderr.strip()}")
        click.echo("  (re-run the 'common' ansible role if /usr/local/sbin/sddc-purge-leases is missing)")
        return
    rc = subprocess.run(
        ["sudo", "-n", "systemctl", "restart", "dnsmasq"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if rc.returncode == 0:
        click.echo(f"  Purged stale leases for {len(macs)} MACs and restarted dnsmasq.")
    else:
        click.echo(f"  WARNING: purged leases but couldn't restart dnsmasq: {rc.stderr.strip()}")


def _write_dnsmasq_reservations(all_vms: list[dict], path: str = "/etc/dnsmasq.d/sddc-talos.conf") -> None:
    """Write a dnsmasq dhcp-host reservation file for the Talos VMs.

    Format: ``dhcp-host=<mac>,<ip>,<name>,infinite`` per VM.
    The infinite lease + deterministic MAC means a VM that boots in
    maintenance mode lands directly on its configured static IP, so
    apply-configs can target it without scraping leases.

    Best-effort: if the path isn't writable (no root), prints a clear
    message with the file contents for the operator to install
    manually. Reloads dnsmasq via ``systemctl reload`` if the write
    succeeds.
    """
    lines = ["# Generated by sddc-cli - do not edit by hand.\n"]
    for vm in all_vms:
        mac = _vm_mac(vm["ip"])
        lines.append(f"dhcp-host={mac},{vm['ip']},{vm['name']},infinite\n")
    body = "".join(lines)

    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)
    except PermissionError, OSError:
        # Fall through to sudo tee - sddc-cli runs as a regular user
        # but the mgmt host has /etc/sudoers.d/sysadmin allowing this
        # specific path (managed by Ansible role 'common' / netboot).
        rc = subprocess.run(
            ["sudo", "-n", "tee", str(target)],
            input=body,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if rc.returncode != 0:
            click.echo(f"  WARNING: cannot write {target} via sudo ({rc.stderr.strip()}); install manually:")
            click.echo("  --- BEGIN ---")
            click.echo(body)
            click.echo("  --- END ---")
            return

    click.echo(f"  Wrote {len(all_vms)} dnsmasq reservations to {target}")
    # Reload dnsmasq. If we don't have permission, warn and continue -
    # the file will be picked up at the next service restart.
    rc = subprocess.run(
        ["sudo", "-n", "systemctl", "reload", "dnsmasq"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if rc.returncode == 0:
        click.echo("  Reloaded dnsmasq.")
    else:
        click.echo("  WARNING: could not reload dnsmasq automatically (run 'sudo systemctl reload dnsmasq' manually).")


def _all_node_ips(config):
    """Yield every Talos VM IP from cluster-config.json."""
    for vm in config.get("vms", {}).get("control_plane", []) + config.get("vms", {}).get("workers", []):
        ip = vm.get("ip")
        if ip:
            yield vm.get("name", ip), ip


def _talos_section(config):
    talos_cfg = config.get("talos") or {}
    if not talos_cfg:
        raise SddcError(
            "cluster-config.json missing 'talos' section. "
            "Add a talos.preload_images list and talos.schematic per the v1.13 uplift docs."
        )
    return talos_cfg
