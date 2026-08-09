"""Incus cluster lifecycle commands."""

import base64
import json
import os
import socket
import ssl
import time

import click

from sddc.config import ConfigError, load_cluster_config, load_nodes
from sddc.output import SddcError
from sddc.tools.cluster import generate_cluster_cert_with_sans as _generate_cluster_cert_with_sans  # re-export
from sddc.tools.incus import incus_api, incus_cmd, wait_for_operation


def _put_cluster_certificate(node_ip, cert_pem, key_pem):
    """Replace a cluster's server cert+key via PUT /1.0/cluster/certificate.

    Incus hot-reloads it; subsequent connections will use the new cert.
    Raises SddcError on failure.
    """
    payload = {"cluster_certificate": cert_pem, "cluster_certificate_key": key_pem}
    result = incus_api(node_ip, "/1.0/cluster/certificate", method="PUT", payload=payload)
    if result is None or result.get("status_code", 0) >= 400:
        raise SddcError(f"Failed to PUT new cluster certificate: {json.dumps(result)[:300]}")


def _refresh_local_remote_pin(node_ip, hostname):
    """After regenerating the cluster cert, the local Incus CLI's
    pinned fingerprint becomes stale. Remove + re-add the remote so it
    pins the new cert.

    Handles default-remote case: incus refuses 'remote remove' on the
    current default, so first switch to local, remove, re-add, switch
    back if it was default."""
    # Check if hostname is the current default - incus emits the marker
    # ' (current)' next to the default remote in 'remote list'.
    ok, stdout, _ = incus_cmd(["remote", "list"], timeout=10)
    is_default = ok and any(line.strip().startswith(f"| {hostname} (current)") for line in stdout.splitlines())
    if is_default:
        incus_cmd(["remote", "switch", "local"], timeout=10)
    incus_cmd(["remote", "remove", hostname], timeout=10)  # ignore failure
    url = f"https://{node_ip}:{_incus_port()}"
    ok, _, stderr = incus_cmd(["remote", "add", hostname, url, "--accept-certificate"], timeout=15)
    if not ok:
        click.echo(f"  WARNING: re-add remote {hostname} failed: {stderr.strip()}", err=True)
        return
    if is_default:
        incus_cmd(["remote", "switch", hostname], timeout=10)


def _incus_port(config_dir=None):
    """Get Incus API port from cluster config."""
    try:
        config = load_cluster_config(config_dir)
        return config.get("incus", {}).get("api_port", 8443)
    except ConfigError:
        return 8443


def _get_server_cert_pem(host, port=None):
    """Retrieve a server's TLS certificate in PEM format."""
    if port is None:
        port = _incus_port()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=10) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as ssock:
            der = ssock.getpeercert(binary_form=True)
            pem = ssl.DER_cert_to_PEM_cert(der)
            return pem


def _get_config_dir(ctx):
    """Get config dir from Click context."""
    return ctx.obj.config_dir if hasattr(ctx.obj, "config_dir") else None


@click.group()
def cluster():
    """Incus cluster lifecycle commands."""
    pass


@cluster.command()
@click.pass_context
def init(ctx):
    """Initialize Incus cluster on the first node.

    \b
    Three steps, all idempotent:
      1. Set core.https_address on the leader (required for clustering)
      2. Enable clustering
      3. Replace the server cert with one whose SANs include every
         configured node's IP+hostname. IncusOS's auto-generated cert
         has only `127.0.0.1`/`::1`/<machine-id> SANs, so cluster
         joining nodes can't verify the leader's identity. We
         regenerate + PUT a cert covering every node up-front so the
         subsequent `cluster join` calls succeed.
    """
    config_dir = _get_config_dir(ctx)
    nodes = load_nodes(config_dir)
    leader = nodes[0]

    click.echo(f"Initializing cluster on {leader.os_hostname} ({leader.os_ip})...")

    # Step 1: core.https_address
    addr_payload = {"config": {"core.https_address": f"{leader.os_ip}:{_incus_port()}"}}
    result = incus_api(leader.os_ip, "/1.0", method="PATCH", payload=addr_payload)
    if result is None:
        raise SddcError("Failed to set core.https_address")
    click.echo(f"  Set core.https_address={leader.os_ip}:{_incus_port()}")

    # Step 2: enable clustering (skip if already enabled)
    cluster_state = incus_api(leader.os_ip, "/1.0/cluster")
    if cluster_state and cluster_state.get("metadata", {}).get("enabled", False):
        click.echo(f"  Clustering already enabled on {leader.os_hostname}")
    else:
        payload = {"server_name": leader.os_hostname, "enabled": True}
        result = incus_api(leader.os_ip, "/1.0/cluster", method="PUT", payload=payload)
        if result is None:
            raise SddcError("Failed to initialize cluster")

        operation = result.get("operation")
        if operation:
            if not wait_for_operation(leader.os_ip, operation):
                raise SddcError("Cluster init operation failed")
        click.echo(f"  Clustering enabled on {leader.os_hostname}")

    # Step 3: replace cluster cert with all-node-SAN cert.
    click.echo("  Generating cluster certificate with all-node SANs...")
    cert_pem, key_pem = _generate_cluster_cert_with_sans(nodes)
    _put_cluster_certificate(leader.os_ip, cert_pem, key_pem)
    click.echo("  Cluster certificate replaced (Incus hot-reloads it)")

    _refresh_local_remote_pin(leader.os_ip, leader.os_hostname)
    # Also refresh the cluster alias remote if it exists - it points at
    # the same leader IP and shares the same stale-pin problem.
    _refresh_local_remote_pin(leader.os_ip, "sddc-cluster")
    click.echo(f"  Re-pinned local Incus remote '{leader.os_hostname}' to new cert")

    click.echo(f"Cluster initialized on {leader.os_hostname}")


@cluster.command(name="regenerate-cert")
@click.pass_context
def regenerate_cert(ctx):
    """Regenerate the cluster server cert with all-node SANs.

    \b
    Use when:
      - You added/removed a node from cluster-config.json (the previous
        cert no longer covers the new IP set).
      - The auto-generated cert from a fresh IncusOS install needs to
        be replaced before cluster join.
      - Recovery after `cluster init` was run on an older version of
        sddc-cli that didn't include the cert-regeneration step.
    """
    config_dir = _get_config_dir(ctx)
    nodes = load_nodes(config_dir)
    leader = nodes[0]

    click.echo(f"Regenerating cluster cert via {leader.os_hostname} ({leader.os_ip})...")
    cert_pem, key_pem = _generate_cluster_cert_with_sans(nodes)
    _put_cluster_certificate(leader.os_ip, cert_pem, key_pem)
    _refresh_local_remote_pin(leader.os_ip, leader.os_hostname)
    # Also refresh the cluster alias remote if it exists - it points at
    # the same leader IP and shares the same stale-pin problem.
    _refresh_local_remote_pin(leader.os_ip, "sddc-cluster")
    click.echo("Cluster certificate replaced + local remote re-pinned.")


def _check_member_in_cluster(leader_ip, hostname):
    """Check if hostname is already a member of the leader's cluster."""
    members = incus_api(leader_ip, "/1.0/cluster/members")
    if not members:
        return False
    for member_url in members.get("metadata", []):
        if isinstance(member_url, str) and member_url.endswith(f"/{hostname}"):
            return True
    return False


def _wait_for_member(leader_ip, hostname, timeout=300):
    """Poll leader's cluster members until hostname appears and is Online."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        member = incus_api(leader_ip, f"/1.0/cluster/members/{hostname}")
        if member:
            status = member.get("metadata", {}).get("status", "")
            message = member.get("metadata", {}).get("message", "")
            if status == "Online":
                return True, f"{status}: {message}"
            # Still joining, keep waiting
        time.sleep(5)
    return False, "Timed out waiting for member to come Online"


def _clean_storage_pool(node_ip, hostname):
    """Remove IncusOS default 'local' storage pool before cluster join.

    IncusOS auto-creates a 'local' ZFS pool on first boot **when the
    incus.yaml seed has apply_defaults=true**. With the leader/joiner
    split (per IncusOS tutorial doc/tutorials/incus-cluster.md and our
    sddc.seed._build_incus_yaml), joiner nodes ship with
    apply_defaults=false and never create a `local` pool - so this
    function is a no-op for properly-built joiner ISOs.

    Kept as defensive recovery for nodes that were generated before the
    leader/joiner split (or with apply_defaults=true in error). The
    issue it works around: if the pool exists, the cluster join fails:

      "Config key 'source' is cluster member specific"

    because the preseed code tries to UPDATE (not CREATE) the existing
    pool and the PUT handler rejects node-specific keys in clustered
    mode. Worse, deleting the pool also deletes its custom volumes
    (custom/logs is the symlink target for /var/lib/incus/logs/), which
    breaks the next step of join (network init wants to write
    dnsmasq.incusbr0.log there). Use joiner-mode seeds to avoid this
    cleanup path entirely.
    """
    pool = incus_api(node_ip, "/1.0/storage-pools/local")
    if pool is None:
        return  # Pool doesn't exist, nothing to do - joiner ISO with apply_defaults=false (preferred path)

    click.echo(
        "  WARNING: 'local' pool present on joining node - recovery path. "
        "Re-build this node's ISO with the joiner seed (apply_defaults=false) "
        "to avoid this. Removing the pool now to unblock join..."
    )

    # Unset server-level storage volume references
    incus_api(
        node_ip,
        "/1.0",
        method="PATCH",
        payload={
            "config": {"storage.backups_volume": "", "storage.images_volume": ""},
        },
    )

    profile_r = incus_api(node_ip, "/1.0/profiles/default")
    if profile_r:
        profile = profile_r.get("metadata", {})
        devices = profile.get("devices", {})
        new_devices = {k: v for k, v in devices.items() if v.get("pool") != "local"}
        if len(new_devices) != len(devices):
            incus_api(
                node_ip,
                "/1.0/profiles/default",
                method="PUT",
                payload={
                    "config": profile.get("config", {}),
                    "description": profile.get("description", ""),
                    "devices": new_devices,
                },
            )

    vols_r = incus_api(node_ip, "/1.0/storage-pools/local/volumes")
    if vols_r:
        for vol_url in vols_r.get("metadata", []):
            incus_api(node_ip, vol_url, method="DELETE")

    result = incus_api(node_ip, "/1.0/storage-pools/local", method="DELETE")
    if result is None:
        click.echo(f"  WARNING: Could not delete 'local' pool on {hostname}", err=True)
    else:
        click.echo("  Removed 'local' pool")


def _clean_stale_certs(leader_ip, known_fps, hostname):
    """Remove stale server certificates from the trust store for hostname."""
    certs = incus_api(leader_ip, "/1.0/certificates")
    if not certs:
        return
    for url in certs.get("metadata", []):
        fp = url.split("/")[-1]
        if fp in known_fps:
            continue
        detail = incus_api(leader_ip, url)
        if detail:
            meta = detail.get("metadata", {})
            if meta.get("type") == "server" and meta.get("name") == hostname:
                incus_api(leader_ip, url, method="DELETE")
                click.echo(f"  Cleaned stale server cert for {hostname}")


@cluster.command()
@click.pass_context
def join(ctx):
    """Join remaining nodes to the cluster."""
    config_dir = _get_config_dir(ctx)
    nodes = load_nodes(config_dir)
    leader = nodes[0]
    leader_ip = leader.os_ip

    # The join payload needs the leader's TLS certificate.
    click.echo(f"Fetching cluster certificate from {leader.os_hostname}...")
    try:
        cluster_cert = _get_server_cert_pem(leader_ip)
    except Exception as e:
        raise SddcError(str(e)) from e
    click.echo("  Got cluster certificate")

    # Collect the certificate fingerprints that must be preserved.
    known_fps = set()
    certs_r = incus_api(leader_ip, "/1.0/certificates")
    if certs_r:
        for url in certs_r.get("metadata", []):
            known_fps.add(url.split("/")[-1])

    for node in nodes[1:]:
        hostname = node.os_hostname
        node_ip = node.os_ip

        click.echo(f"\nAdding {hostname} ({node_ip}) to cluster...")

        # Check if already in THIS cluster (not just any cluster)
        if _check_member_in_cluster(leader_ip, hostname):
            click.echo(f"  {hostname} already in cluster, skipping")
            continue

        if incus_api(node_ip, "/1.0", timeout=10) is None:
            click.echo(f"  WARNING: {hostname} API unreachable, skipping")
            continue

        # Clustering already enabled here means stale state from a failed join.
        cluster_result = incus_api(node_ip, "/1.0/cluster")
        if cluster_result and cluster_result.get("metadata", {}).get("enabled", False):
            click.echo(f"  WARNING: {hostname} has stale clustering enabled, disabling...")
            result = incus_api(node_ip, "/1.0/cluster", method="PUT", payload={"server_name": "", "enabled": False})
            if result is None:
                raise SddcError(f"Failed to disable stale clustering on {hostname}")
            click.echo(f"  Waiting for {hostname} API to restart...")
            for _ in range(60):
                time.sleep(5)
                test = incus_api(node_ip, "/1.0", timeout=5)
                if test is not None:
                    break
            else:
                raise SddcError(f"{hostname} API did not recover after disabling clustering")
            click.echo(f"  {hostname} API recovered")

        # Remove IncusOS default storage pool (blocks join if present)
        _clean_storage_pool(node_ip, hostname)

        # Stale server certs linger from previous failed joins; clean them.
        _clean_stale_certs(leader_ip, known_fps, hostname)

        # Set core.https_address on joining node (required - cannot use wildcard)
        addr_payload = {"config": {"core.https_address": f"{node_ip}:{_incus_port()}"}}
        result = incus_api(node_ip, "/1.0", method="PATCH", payload=addr_payload)
        if result is None:
            click.echo(f"  WARNING: Could not set core.https_address on {hostname}")
        else:
            click.echo(f"  Set core.https_address={node_ip}:{_incus_port()}")

        # Generate join token on leader (don't wait for operation -- token
        # operations stay Running until consumed, metadata is in the POST response)
        result = incus_api(leader_ip, "/1.0/cluster/members", method="POST", payload={"server_name": hostname})
        if result is None:
            raise SddcError(f"Failed to generate join token for {hostname}")

        op_meta = result.get("metadata", {}).get("metadata", {})
        if not op_meta.get("secret"):
            raise SddcError(f"Token response missing secret for {hostname}: {json.dumps(result)[:300]}")

        token_data = {
            "server_name": op_meta.get("serverName", hostname),
            "fingerprint": op_meta.get("fingerprint", ""),
            "addresses": op_meta.get("addresses", []),
            "secret": op_meta.get("secret", ""),
            "expires_at": op_meta.get("expiresAt", ""),
        }
        token = base64.b64encode(json.dumps(token_data).encode()).decode()
        click.echo("  Join token generated")

        # Join node -- CRITICAL: cluster_address is required, otherwise
        # Incus bootstraps a NEW standalone cluster instead of joining.
        # member_config provides per-node values for the "local" ZFS pool.
        join_payload = {
            "server_name": hostname,
            "enabled": True,
            "cluster_address": f"{leader_ip}:{_incus_port()}",
            "server_address": f"{node_ip}:{_incus_port()}",
            "cluster_certificate": cluster_cert,
            "cluster_token": token,
            "member_config": [
                {"entity": "storage-pool", "name": "local", "key": "source", "value": "local/incus"},
                {"entity": "storage-pool", "name": "local", "key": "zfs.pool_name", "value": "local/incus"},
            ],
        }
        result = incus_api(node_ip, "/1.0/cluster", method="PUT", payload=join_payload, timeout=120)

        # The PUT returns an async operation. Try to wait for it on the joining
        # node. If the API restarts (success case), the wait will fail -- that's OK.
        if result and result.get("operation"):
            op_url = result["operation"]
            click.echo("  Join operation started, waiting...")
            wait_r = incus_api(node_ip, f"{op_url}/wait?timeout=120", timeout=130)
            if wait_r:
                op_status = wait_r.get("metadata", {}).get("status", "")
                op_err = wait_r.get("metadata", {}).get("err", "")
                if op_status == "Failure":
                    raise SddcError(f"Join failed: {op_err}")
        elif result is None:
            # Connection lost during join -- may be expected (API restart)
            click.echo("  Join request sent (connection lost, checking leader...)")

        # Poll the LEADER's member list until the new member appears Online.
        click.echo(f"  Waiting for {hostname} to appear in cluster...")
        ok, detail = _wait_for_member(leader_ip, hostname, timeout=300)
        if not ok:
            raise SddcError(f"{hostname} did not join cluster: {detail}")

        click.echo(f"  {hostname} joined cluster ({detail})")
        # Track the new cert as known so we don't delete it for the next node
        new_certs = incus_api(leader_ip, "/1.0/certificates")
        if new_certs:
            for url in new_certs.get("metadata", []):
                known_fps.add(url.split("/")[-1])
        time.sleep(5)

    click.echo("\nAll nodes joined cluster")


@cluster.command(name="setup-network")
@click.pass_context
def setup_network(ctx):
    """Configure host networking on all nodes via IncusOS system API.

    Sets eno1 as management/cluster/instances NIC (DHCP) and eno3 as
    storage NIC with static IP and jumbo frames (MTU 9000).
    """
    config_dir = _get_config_dir(ctx)
    nodes = load_nodes(config_dir)
    config = load_cluster_config(config_dir)
    storage_mtu = config.get("networks", {}).get("storage", {}).get("mtu", 9000)

    skipped = []
    for node in nodes:
        click.echo(f"[{node.os_hostname}] Configuring network via IncusOS API...")

        # Read current config to get MAC addresses and preserve dns/time.
        # Skip unreachable nodes with a warning rather than aborting the
        # whole run - a partially-built cluster (e.g. one node out for
        # repair) should still get the rest of the fleet configured.
        current = incus_api(node.os_ip, "/os/1.0/system/network")
        if current is None:
            click.echo(f"  WARNING: {node.os_hostname} unreachable, skipping")
            skipped.append(node.os_hostname)
            continue

        current_config = current.get("metadata", {}).get("config", {})
        current_interfaces = current_config.get("interfaces", [])

        # Find MACs from current config (IncusOS uses logical names: mgmt, storage)
        mac_map = {}
        for iface in current_interfaces:
            mac_map[iface.get("name", "")] = iface.get("hwaddr", "")

        # Build new config: mgmt (management) + storage, using IncusOS logical names
        mgmt_hwaddr = mac_map.get("mgmt", mac_map.get("eno1", ""))
        storage_hwaddr = mac_map.get("storage", mac_map.get("eno3", ""))
        new_config = {
            "config": {
                "interfaces": [
                    {
                        "name": "mgmt",
                        "hwaddr": mgmt_hwaddr,
                        "addresses": [f"{node.os_ip}/24"],
                        "routes": [
                            {
                                "to": "0.0.0.0/0",
                                "via": config.get("networks", {}).get("management", {}).get("gateway", "10.10.1.1"),
                            }
                        ],
                        "roles": ["management", "cluster", "instances"],
                    },
                    {
                        "name": "storage",
                        "hwaddr": storage_hwaddr,
                        "addresses": [f"{node.storage_ip}/24"],
                        "mtu": storage_mtu,
                        "roles": ["storage"],
                    },
                ],
                "dns": current_config.get("dns", {}),
                "time": current_config.get("time", {"timezone": "UTC"}),
            }
        }

        result = incus_api(node.os_ip, "/os/1.0/system/network", method="PUT", payload=new_config)
        if result is None:
            raise SddcError(f"Failed to apply network config on {node.os_hostname}")

        click.echo(f"  mgmt: {node.os_ip}/24, roles=[management, cluster, instances]")
        click.echo(f"  storage: {node.storage_ip}/24, MTU {storage_mtu}, roles=[storage]")

    click.echo("\nVerifying storage network (via IncusOS API)...")
    time.sleep(3)
    for node in nodes:
        if node.os_hostname in skipped:
            click.echo(f"  {node.os_hostname}: SKIPPED (unreachable)")
            continue
        state_result = incus_api(node.os_ip, "/os/1.0/system/network")
        if state_result:
            interfaces = state_result.get("metadata", {}).get("state", {}).get("interfaces", {})
            storage_iface = interfaces.get("storage", {})
            addrs = storage_iface.get("addresses", [])
            mtu = storage_iface.get("mtu", "?")
            net_state = storage_iface.get("state", "?")
            ok = node.storage_ip in addrs and net_state == "routable"
            status = "OK" if ok else "PROBLEM"
            click.echo(f"  {node.os_hostname}: {addrs} MTU={mtu} state={net_state} [{status}]")
        else:
            click.echo(f"  {node.os_hostname}: ERROR querying API")
    if skipped:
        click.echo(f"\nNote: skipped {len(skipped)} unreachable node(s): {', '.join(skipped)}")


@cluster.command(name="setup-bridge")
@click.pass_context
def setup_bridge(ctx):
    """Create bridged network profile for VM networking.

    IncusOS auto-creates bridges behind each NIC. The 'instances' role on
    eno1 (set by setup-network) allows VMs to attach via bridged NIC.
    This command creates a profile that attaches VM eth0 to the eno1 bridge.
    """
    click.echo("Creating bridged network profile for VM networking...")

    ok, _, stderr = incus_cmd(["profile", "create", "bridged-mgmt"], timeout=10)
    if not ok and "already exists" not in stderr:
        click.echo(f"WARNING: {stderr.strip()}")

    # Add bridged NIC device pointing to mgmt bridge (physical management network).
    # IncusOS creates mgmt as an unmanaged bridge when it has the "instances" role.
    # Using mgmt gives VMs direct access to 10.10.1.0/24 (DHCP from mgmt server).
    # Do NOT use incusbr0 -- that's a NAT bridge with its own private subnet.
    ok, _, stderr = incus_cmd(
        [
            "profile",
            "device",
            "add",
            "bridged-mgmt",
            "eth0",
            "nic",
            "nictype=bridged",
            "parent=mgmt",
        ],
        timeout=10,
    )
    if ok:
        click.echo("  bridged-mgmt profile configured (parent=mgmt)")
    else:
        if "already exists" in stderr:
            click.echo("  bridged-mgmt profile already configured")
        else:
            click.echo(f"  WARNING: {stderr.strip()}")


@cluster.command(name="setup-remote")
@click.pass_context
def setup_remote(ctx):
    """Configure Incus remote on management host."""
    config_dir = _get_config_dir(ctx)
    nodes = load_nodes(config_dir)
    leader_ip = nodes[0].os_ip

    click.echo("Configuring Incus remote on management host...")

    ok, _, stderr = incus_cmd(
        ["remote", "add", "sddc-cluster", f"{leader_ip}:{_incus_port()}", "--accept-certificate", "--auth-type=tls"],
        timeout=30,
    )
    if ok:
        click.echo("  Remote 'sddc-cluster' added")
    elif "already exists" in stderr:
        click.echo("  Remote 'sddc-cluster' already exists")
    else:
        click.echo(f"  WARNING: {stderr.strip()}")

    incus_cmd(["remote", "switch", "sddc-cluster"], timeout=10)
    click.echo("  Switched to remote 'sddc-cluster'")


@cluster.command()
@click.pass_context
def status(ctx):
    """Show cluster membership status."""
    config_dir = _get_config_dir(ctx)
    nodes = load_nodes(config_dir)
    leader_ip = nodes[0].os_ip

    result = incus_api(leader_ip, "/1.0/cluster/members")
    if result is None:
        raise SddcError("Cannot query cluster members")

    members = result.get("metadata", [])
    click.echo(f"Cluster members ({len(members)}):")
    for member_url in members:
        if isinstance(member_url, str):
            member_data = incus_api(leader_ip, member_url)
            if member_data:
                name = member_data.get("metadata", {}).get("server_name", "unknown")
                status = member_data.get("metadata", {}).get("status", "unknown")
                click.echo(f"  {name}: {status}")


@cluster.command()
@click.pass_context
def verify(ctx):
    """Verify Incus cluster health."""
    config_dir = _get_config_dir(ctx)
    nodes = load_nodes(config_dir)
    failures = 0

    click.echo("=== Incus Cluster Verification ===\n")

    # 1. Node API connectivity
    click.echo("1. Node API Connectivity:")
    for node in nodes:
        result = incus_api(node.os_ip, "/1.0")
        ok = result is not None
        status = "PASS" if ok else "FAIL"
        click.echo(f"  [{status}] {node.os_hostname} ({node.os_ip}:{_incus_port()})")
        if not ok:
            failures += 1

    # 2. Cluster membership
    click.echo("\n2. Cluster Membership:")
    leader_ip = nodes[0].os_ip
    result = incus_api(leader_ip, "/1.0/cluster/members")
    if result:
        members = result.get("metadata", [])
        ok = len(members) == len(nodes)
        click.echo(f"  [{'PASS' if ok else 'FAIL'}] Member count: {len(members)} (expected {len(nodes)})")
        if not ok:
            failures += 1

        for member_url in members:
            if isinstance(member_url, str):
                member_data = incus_api(leader_ip, member_url)
                if member_data:
                    name = member_data.get("metadata", {}).get("server_name", "?")
                    mstatus = member_data.get("metadata", {}).get("status", "?")
                    ok = mstatus == "Online"
                    click.echo(f"  [{'PASS' if ok else 'FAIL'}] {name}: {mstatus}")
                    if not ok:
                        failures += 1
    else:
        click.echo("  [FAIL] Cannot query cluster members")
        failures += 1

    # 3. Storage network (via IncusOS system API)
    click.echo("\n3. Storage Network:")
    for node in nodes:
        net_result = incus_api(node.os_ip, "/os/1.0/system/network")
        if net_result:
            interfaces = net_result.get("metadata", {}).get("state", {}).get("interfaces", {})
            storage_iface = interfaces.get("storage", interfaces.get("eno3", {}))
            addrs = storage_iface.get("addresses", [])
            mtu = storage_iface.get("mtu", 0)
            net_state = storage_iface.get("state", "")
            ok = node.storage_ip in addrs and mtu == 9000 and net_state == "routable"
            detail = f"addr={addrs} MTU={mtu} state={net_state}"
            click.echo(f"  [{'PASS' if ok else 'FAIL'}] {node.os_hostname} storage ({node.storage_ip}) - {detail}")
        else:
            ok = False
            click.echo(f"  [FAIL] {node.os_hostname} - cannot query IncusOS network API")
        if not ok:
            failures += 1

    # 4. TLS auth
    click.echo("\n4. TLS Client Authentication:")
    cert_exists = os.path.exists(os.path.expanduser("~/.config/incus/client.crt"))
    key_exists = os.path.exists(os.path.expanduser("~/.config/incus/client.key"))
    click.echo(f"  [{'PASS' if cert_exists else 'FAIL'}] Client certificate exists")
    click.echo(f"  [{'PASS' if key_exists else 'FAIL'}] Client key exists")
    if not cert_exists:
        failures += 1
    if not key_exists:
        failures += 1

    if cert_exists and key_exists:
        result = incus_api(leader_ip, "/1.0")
        auth = result.get("metadata", {}).get("auth", "") if result else ""
        ok = auth == "trusted"
        click.echo(f"  [{'PASS' if ok else 'FAIL'}] Authenticated as: {auth}")
        if not ok:
            failures += 1

    # 5. Incus CLI remote
    click.echo("\n5. Incus CLI Remote:")
    ok, stdout, _ = incus_cmd(["remote", "list", "--format", "json"], timeout=10)
    if ok:
        remotes = json.loads(stdout)
        has_remote = "sddc-cluster" in remotes
        click.echo(f"  [{'PASS' if has_remote else 'FAIL'}] Remote 'sddc-cluster' configured")
        if not has_remote:
            failures += 1
    else:
        click.echo("  [FAIL] incus CLI not available")
        failures += 1

    click.echo(f"\n{'=' * 40}")
    if failures == 0:
        click.echo("All checks passed")
    else:
        click.echo(f"{failures} check(s) failed")
        raise click.exceptions.Exit(1)
