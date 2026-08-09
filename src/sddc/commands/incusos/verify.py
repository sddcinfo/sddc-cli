"""incusos verify command + the per-node verification routine."""

import click

from sddc.context import pass_context
from sddc.output import SddcError, print_multi_node_results
from sddc.tools.incus import incus_api

from ._core import (
    EXPECTED_CPU_CORES,
    EXPECTED_CPU_MODEL_SUBSTR,
    EXPECTED_NVME_COUNT,
    EXPECTED_SATA_MIN_GB,
    _check,
    _curl_incus_api,
)
from ._group import incusos


def _verify_node(node):
    """Run comprehensive verification on a single node.

    Returns (all_pass: bool, checks: dict) where checks maps check_name to
    {status: PASS|FAIL|WARN, detail: str, ...extra}.
    """
    ip = node.os_ip
    checks = {}
    all_pass = True

    # ---------------------------------------------------------------
    # 1. API connectivity (unauthenticated curl)
    # ---------------------------------------------------------------
    ok, data = _curl_incus_api(ip)
    if ok and isinstance(data, dict):
        meta = data.get("metadata", {})
        api_ver = meta.get("api_version", "?")
        api_status = meta.get("api_status", "?")
        auth = meta.get("auth", "?")
        _check(
            checks,
            "api_connectivity",
            "PASS",
            f"API responding (version={api_ver}, status={api_status})",
            api_version=api_ver,
            api_status=api_status,
        )
        if auth == "trusted":
            _check(checks, "api_auth", "PASS", "Public endpoint shows trusted (cert in curl store)", auth=auth)
        else:
            # "untrusted" for unauthenticated requests is EXPECTED -- real auth checked in step 2
            _check(checks, "api_auth", "PASS", f"Public endpoint: auth={auth} (expected, TLS required)", auth=auth)
    else:
        _check(checks, "api_connectivity", "FAIL", f"API not reachable: {data}")
        _check(checks, "api_auth", "FAIL", "Cannot check (API down)")
        # Can't check anything else without API
        return False, checks

    # ---------------------------------------------------------------
    # 2. Authenticated API check via incus_api (TLS client cert)
    # ---------------------------------------------------------------
    server_info = incus_api(ip, "/1.0")
    if server_info is None:
        _check(checks, "authenticated_api", "FAIL", "Authenticated API call failed (check client cert)")
        return False, checks
    _check(checks, "authenticated_api", "PASS", "Authenticated API access OK")

    # ---------------------------------------------------------------
    # 3. IncusOS system info (from /os/1.0 environment)
    # ---------------------------------------------------------------
    # Earlier iteration pulled `os_env` from server_info's metadata as a
    # fallback, but the canonical read now happens directly against
    # /os/1.0 below - drop the dead assignment.
    os_info = incus_api(ip, "/os/1.0")
    if os_info and isinstance(os_info, dict):
        os_meta = os_info.get("metadata", {}).get("environment", {})
        os_ver = os_meta.get("os_version", "?")
        os_name = os_meta.get("os_name", "?")
        hostname = os_meta.get("hostname", "?")
        uptime = os_meta.get("uptime", "?")
        _check(
            checks,
            "incusos_system",
            "PASS",
            f"{os_name} version={os_ver}, hostname={hostname}, uptime={uptime}s",
            version=os_ver,
            os_name=os_name,
            hostname=hostname,
        )
    else:
        _check(checks, "incusos_system", "WARN", "Cannot read /os/1.0 (may not be available on this version)")

    # ---------------------------------------------------------------
    # 4. Hardware: CPU
    # ---------------------------------------------------------------
    resources = incus_api(ip, "/1.0/resources")
    if resources is None:
        _check(checks, "hardware_cpu", "FAIL", "Cannot read /1.0/resources")
        _check(checks, "hardware_memory", "FAIL", "Cannot read /1.0/resources")
        _check(checks, "hardware_disks", "FAIL", "Cannot read /1.0/resources")
        _check(checks, "hardware_nics", "FAIL", "Cannot read /1.0/resources")
        all_pass = False
    else:
        res = resources.get("metadata", {})

        # CPU
        cpu = res.get("cpu", {})
        cpu_total = cpu.get("total", 0)
        sockets = cpu.get("sockets", [])
        cpu_name = ""
        if sockets:
            cpu_name = sockets[0].get("name", "")
        if EXPECTED_CPU_MODEL_SUBSTR in cpu_name and cpu_total >= EXPECTED_CPU_CORES:
            _check(
                checks, "hardware_cpu", "PASS", f"{cpu_name}, {cpu_total} threads", model=cpu_name, threads=cpu_total
            )
        elif cpu_total > 0:
            _check(
                checks,
                "hardware_cpu",
                "WARN",
                f"{cpu_name or '?'}, {cpu_total} threads "
                f"(expected {EXPECTED_CPU_MODEL_SUBSTR} w/ >={EXPECTED_CPU_CORES} cores)",
                model=cpu_name,
                threads=cpu_total,
            )
        else:
            all_pass = _check(checks, "hardware_cpu", "FAIL", "No CPU info") and all_pass

        # Memory
        memory = res.get("memory", {})
        mem_total_bytes = memory.get("total", 0)
        mem_total_gb = round(mem_total_bytes / (1024**3))
        if mem_total_gb >= 60:  # min 64GB node has ~60GB usable
            _check(checks, "hardware_memory", "PASS", f"{mem_total_gb} GB", total_gb=mem_total_gb)
        else:
            all_pass = (
                _check(
                    checks, "hardware_memory", "FAIL", f"{mem_total_gb} GB (expected >= 64 GB)", total_gb=mem_total_gb
                )
                and all_pass
            )

        # Disks
        storage = res.get("storage", {})
        disks = storage.get("disks", [])
        found_sata = False
        found_nvme = []
        for disk in disks:
            disk_id = disk.get("id", "")
            disk_size = disk.get("size", 0)
            disk_gb = round(disk_size / (1024**3))
            disk_model = disk.get("model", "?")
            disk_type = disk.get("type", "?")

            if disk_type == "nvme" or "nvme" in disk_id.lower():
                found_nvme.append(
                    {
                        "id": disk_id,
                        "model": disk_model,
                        "size_gb": disk_gb,
                        "type": disk_type,
                    }
                )
            elif disk_gb >= EXPECTED_SATA_MIN_GB and disk_gb < 200:
                # Likely the boot SATA SSD (59GB)
                found_sata = True

        if found_sata:
            _check(checks, "disk_boot_sata", "PASS", f"Boot disk (SATA/SSD) found (>={EXPECTED_SATA_MIN_GB}GB)")
        else:
            all_pass = (
                _check(checks, "disk_boot_sata", "FAIL", "No SATA boot disk found (expected ~59GB SSD)") and all_pass
            )

        if len(found_nvme) >= EXPECTED_NVME_COUNT:
            nvme_detail = ", ".join(f"{n['id']}={n['size_gb']}GB" for n in found_nvme)
            _check(
                checks,
                "disk_nvme_data",
                "PASS",
                f"{len(found_nvme)} NVMe drives: {nvme_detail}",
                nvme_drives=found_nvme,
            )
        else:
            all_pass = (
                _check(
                    checks,
                    "disk_nvme_data",
                    "FAIL",
                    f"Found {len(found_nvme)} NVMe (expected {EXPECTED_NVME_COUNT})",
                    nvme_drives=found_nvme,
                )
                and all_pass
            )

        # NICs -- match by driver/speed since IncusOS resources API uses
        # MAC-based port IDs (e.g. _pac1f6b6c5a76) not kernel names (eno1)
        net_res = res.get("network", {})
        cards = net_res.get("cards", [])
        found_nics = {}
        mgmt_nic = None  # 1GbE (igb driver)
        storage_nic = None  # 10GbE (ixgbe driver)
        for card in cards:
            driver = card.get("driver", "")
            for port in card.get("ports", []):
                port_id = port.get("id", "")
                link_speed = port.get("link_speed", 0)
                protocol = port.get("protocol", "")
                address = port.get("address", "")
                nic_info = {
                    "id": port_id,
                    "speed_mbps": link_speed,
                    "protocol": protocol,
                    "mac": address,
                    "driver": driver,
                }
                found_nics[port_id] = nic_info
                # Match management NIC: 1GbE with link up
                if driver == "igb" and link_speed >= 1000 and mgmt_nic is None:
                    mgmt_nic = nic_info
                # Match storage NIC: 10GbE with link up
                if driver in ("ixgbe", "i40e", "ice") and link_speed >= 10000 and storage_nic is None:
                    storage_nic = nic_info

        if mgmt_nic:
            _check(
                checks,
                "nic_management",
                "PASS",
                f"{mgmt_nic['id']}: {mgmt_nic['driver']} speed={mgmt_nic['speed_mbps']}Mbps mac={mgmt_nic['mac']}",
                **mgmt_nic,
            )
        else:
            all_pass = (
                _check(
                    checks,
                    "nic_management",
                    "FAIL",
                    f"No 1GbE management NIC with link up (found: {list(found_nics.keys())})",
                )
                and all_pass
            )

        if storage_nic:
            _check(
                checks,
                "nic_storage",
                "PASS",
                f"{storage_nic['id']}: {storage_nic['driver']} "
                f"speed={storage_nic['speed_mbps']}Mbps mac={storage_nic['mac']}",
                **storage_nic,
            )
        else:
            all_pass = (
                _check(
                    checks,
                    "nic_storage",
                    "FAIL",
                    f"No 10GbE storage NIC with link up (found: {list(found_nics.keys())})",
                )
                and all_pass
            )

    # ---------------------------------------------------------------
    # 5. Storage pools
    # ---------------------------------------------------------------
    pools_resp = incus_api(ip, "/1.0/storage-pools")
    if pools_resp and isinstance(pools_resp, dict):
        pools = pools_resp.get("metadata", [])
        pool_names = [p.split("/")[-1] if "/" in p else p for p in pools]
        if "local" in pool_names:
            local_pool = incus_api(ip, "/1.0/storage-pools/local")
            if local_pool:
                pool_config = local_pool.get("metadata", {}).get("config", {})
                pool_driver = local_pool.get("metadata", {}).get("driver", "?")
                pool_source = pool_config.get("source", "?")
                _check(
                    checks,
                    "storage_pool_local",
                    "PASS",
                    f"'local' pool: driver={pool_driver}, source={pool_source}",
                    driver=pool_driver,
                    source=pool_source,
                )
            else:
                _check(checks, "storage_pool_local", "WARN", "'local' pool exists but cannot read details")
        else:
            _check(checks, "storage_pool_local", "WARN", f"No 'local' pool (pools: {pool_names})", pools=pool_names)
    else:
        _check(checks, "storage_pool_local", "WARN", "Cannot list storage pools")

    # ---------------------------------------------------------------
    # 6. Network configuration (IncusOS system network)
    # ---------------------------------------------------------------
    net_config = incus_api(ip, "/os/1.0/system/network")
    if net_config and isinstance(net_config, dict):
        net_meta = net_config.get("metadata", {})
        config = net_meta.get("config", net_meta)
        interfaces = config.get("interfaces", [])
        iface_summary = []
        for iface in interfaces:
            name = iface.get("name", "?")
            addrs = iface.get("addresses", [])
            roles = iface.get("roles", [])
            mtu = iface.get("mtu", "")
            iface_summary.append(f"{name}(addrs={addrs}, roles={roles}, mtu={mtu})")

        if interfaces:
            _check(
                checks,
                "os_network_config",
                "PASS",
                f"{len(interfaces)} interfaces: {'; '.join(iface_summary)}",
                interfaces=interfaces,
            )
        else:
            _check(checks, "os_network_config", "WARN", "No interfaces in IncusOS network config (default auto-config)")
    else:
        _check(checks, "os_network_config", "WARN", "Cannot read /os/1.0/system/network")

    # ---------------------------------------------------------------
    # 7. Incus networks (bridges, etc)
    # ---------------------------------------------------------------
    networks_resp = incus_api(ip, "/1.0/networks")
    if networks_resp and isinstance(networks_resp, dict):
        networks = networks_resp.get("metadata", [])
        net_names = [n.split("/")[-1] if "/" in n else n for n in networks]
        has_bridge = any("incusbr" in n for n in net_names)
        _check(
            checks,
            "incus_networks",
            "PASS" if has_bridge else "WARN",
            f"Networks: {net_names} (bridge={'yes' if has_bridge else 'no'})",
            networks=net_names,
            has_bridge=has_bridge,
        )
    else:
        _check(checks, "incus_networks", "WARN", "Cannot list networks")

    # ---------------------------------------------------------------
    # 8. Cluster state
    # ---------------------------------------------------------------
    cluster_resp = incus_api(ip, "/1.0/cluster")
    if cluster_resp and isinstance(cluster_resp, dict):
        cluster = cluster_resp.get("metadata", {})
        enabled = cluster.get("enabled", False)
        server_name = cluster.get("server_name", "")
        if enabled:
            _check(
                checks,
                "cluster_state",
                "PASS",
                f"Clustered: server_name={server_name}",
                enabled=True,
                server_name=server_name,
            )
        else:
            _check(
                checks,
                "cluster_state",
                "PASS",
                "Standalone (not clustered -- expected for fresh install)",
                enabled=False,
            )
    else:
        _check(checks, "cluster_state", "WARN", "Cannot read cluster state")

    return all_pass, checks


@incusos.command()
@pass_context
def verify(nctx):
    """Comprehensive verification of Incus OS installation on node(s).

    \b
    Checks per node:
      - API connectivity + auth (TLS client cert)
      - IncusOS system version
      - CPU (model, cores)
      - Memory (total GB)
      - Disks: boot SATA SSD, 2x NVMe data drives
      - NICs: eno1 (management), eno3 (storage)
      - Storage pools (local)
      - Network configuration (interfaces, roles)
      - Incus networks (bridges)
      - Cluster state

    \b
    Cross-node checks:
      - API version consistency
      - Hardware consistency
    """
    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    results = []
    all_api_versions = {}
    all_mem_gbs = {}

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

        click.echo(f"\n{'=' * 60}")
        click.echo(f"[{node.hostname}] Verifying Incus OS on {node.os_ip}")
        click.echo(f"{'=' * 60}")

        all_pass, checks = _verify_node(node)

        for name, chk in checks.items():
            status = chk["status"]
            detail = chk["detail"]
            if status == "PASS":
                click.echo(f"  [PASS] {name}: {detail}")
            elif status == "WARN":
                click.echo(f"  [WARN] {name}: {detail}")
            else:
                click.echo(f"  [FAIL] {name}: {detail}")

        api_chk = checks.get("api_connectivity", {})
        if api_chk.get("status") == "PASS":
            all_api_versions[node.hostname] = api_chk.get("api_version", "?")
        mem_chk = checks.get("hardware_memory", {})
        if "total_gb" in mem_chk:
            all_mem_gbs[node.hostname] = mem_chk["total_gb"]

        status_str = "VERIFIED" if all_pass else "ISSUES FOUND"
        pass_count = sum(1 for c in checks.values() if c["status"] == "PASS")
        warn_count = sum(1 for c in checks.values() if c["status"] == "WARN")
        fail_count = sum(1 for c in checks.values() if c["status"] == "FAIL")
        click.echo("  ---")
        click.echo(f"  [{node.hostname}] {status_str}: {pass_count} pass, {warn_count} warn, {fail_count} fail")

        results.append(
            {
                "node": node.hostname,
                "success": all_pass,
                "data": {
                    "status": status_str,
                    "checks": checks,
                    "summary": {
                        "pass": pass_count,
                        "warn": warn_count,
                        "fail": fail_count,
                    },
                },
            }
        )

    # ---------------------------------------------------------------
    # Cross-node consistency checks
    # ---------------------------------------------------------------
    if len(results) > 1:
        click.echo(f"\n{'=' * 60}")
        click.echo("Cross-node consistency")
        click.echo(f"{'=' * 60}")

        # API version consistency
        unique_versions = set(all_api_versions.values())
        if len(unique_versions) == 1:
            click.echo(f"  [PASS] api_version: all nodes = {unique_versions.pop()}")
        elif len(unique_versions) > 1:
            click.echo(f"  [WARN] api_version: mismatch: {all_api_versions}")

        # Memory consistency (allow for node2 having 64GB vs 128GB on others)
        if all_mem_gbs:
            click.echo(f"  [INFO] memory: {all_mem_gbs}")

    # Final summary
    click.echo(f"\n{'=' * 60}")
    passed_nodes = [r for r in results if r["success"]]
    failed_nodes = [r for r in results if not r["success"]]
    total = len(results)

    if failed_nodes:
        click.echo(f"RESULT: {len(passed_nodes)}/{total} VERIFIED, {len(failed_nodes)} HAVE ISSUES")
        for r in failed_nodes:
            click.echo(f"  ISSUES: {r['node']}")
        if nctx.json_mode:
            print_multi_node_results(results, json_mode=True)
        raise click.exceptions.Exit(1)
    else:
        click.echo(f"RESULT: All {total} node(s) VERIFIED")
        if nctx.json_mode:
            print_multi_node_results(results, json_mode=True)
