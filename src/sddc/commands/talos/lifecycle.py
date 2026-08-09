"""Talos cluster lifecycle: generate-configs, create-vms,
apply-configs, bootstrap."""

import json
import os
import subprocess
import time

import click
import yaml  # type: ignore[import-untyped]

from sddc.config import dap_host_records, dap_registry_ca_b64, load_cluster_config
from sddc.output import SddcError
from sddc.tools.incus import incus_cmd
from sddc.tools.talosctl import (
    apply_config,
    bootstrap,
    cluster_build_dir,
    cluster_kubeconfig,
    cluster_secrets_file,
    cluster_talosconfig,
    config_endpoint,
    config_merge,
    config_node,
    gen_config,
    gen_secrets,
    get_kubeconfig,
    health,
    service,
    talosctl_cmd,
    validate_config,
    version,
)


def _talos_extra_host_entries(config: dict) -> list[dict]:
    """Talos machine.network.extraHostEntries for the DAP hostnames.

    The runner gets a /etc/hosts pin; the Talos NODES need the same so
    containerd can pull registry.sddc.info/... images for the NEO/portal
    workloads. Grouped by IP (Talos schema: [{ip, aliases:[...]}]).
    Empty for lab-current (no DAP metallb IPs) -> live cluster unchanged.
    """
    by_ip: dict[str, list[str]] = {}
    for host, ip in sorted(dap_host_records(config).items()):
        by_ip.setdefault(ip, []).append(host)
    return [{"ip": ip, "aliases": hosts} for ip, hosts in sorted(by_ip.items())]


def _dap_registries_config(config: dict, cluster: str | None) -> dict | None:
    """Talos machine.registries for the DAP registry CA, or None.

    DNS (extraHostEntries) alone isn't enough - containerd then rejects
    the registry's cert ("x509: signed by unknown authority"). Pin the
    sddc-dap CA so the nodes trust registry.sddc.info, mirroring the
    runner's CA trust. None unless the cluster has both the registry IP
    and a CA file (so lab-current stays untouched).
    """
    ca_b64 = dap_registry_ca_b64(cluster)
    mlb = config.get("metallb", {}) or {}
    if not ca_b64 or not mlb.get("registry_ip"):
        return None
    domain = (config.get("cluster", {}) or {}).get("domain", "sddc.info")
    return {"config": {f"registry.{domain}": {"tls": {"ca": ca_b64}}}}


def _dap_node_patch_ops(config: dict, cluster: str | None) -> list[dict]:
    """RFC6902 ops to make a node able to pull from the DAP registry:
    extraHostEntries (DNS) + registries.config (CA trust). Empty list
    for any cluster without DAP metallb IPs (e.g. lab-current)."""
    ops: list[dict] = []
    ehe = _talos_extra_host_entries(config)
    if ehe:
        ops.append({"op": "add", "path": "/machine/network/extraHostEntries", "value": ehe})
    reg = _dap_registries_config(config, cluster)
    if reg:
        ops.append({"op": "add", "path": "/machine/registries", "value": reg})
    return ops


from ._core import (
    _etcd_running,
    _host_pingable,
    _purge_stale_vm_leases,
    _vm_mac,
    _write_dnsmasq_reservations,
    control_plane_names,
)
from ._group import _cluster_arg, _get_cluster, _get_config_dir, _image_alias, talos


@talos.command(name="generate-configs")
@click.option("--force", is_flag=True, help="Regenerate even if configs exist.")
@click.option(
    "--validate-only",
    is_flag=True,
    help="After generating, run `talosctl validate` on every config and fail "
    "on any error (use to gate a pinned Talos/k8s pair before creating VMs).",
)
@click.pass_context
def generate_configs(ctx, force, validate_only):
    """Generate Talos machine configs for all VMs.

    Per-cluster isolation: non-default clusters write to
    build/talos-configs/<cluster>/ + <cluster>-talos-secrets.yaml so a
    parallel build never overwrites the live cluster's talosconfig.
    """
    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    k8s = config["kubernetes"]
    kube_ver = (config.get("talos") or {}).get("kubernetes_version")

    cl = _cluster_arg(ctx)
    build_dir = cluster_build_dir(cl)
    secrets_file = cluster_secrets_file(cl)

    build_dir.mkdir(parents=True, exist_ok=True)

    # Step 1: Generate secrets
    if secrets_file.exists() and not force:
        click.echo(f"Secrets already exist at {secrets_file}")
    else:
        secrets_file.parent.mkdir(parents=True, exist_ok=True)
        click.echo("Generating Talos cluster secrets...")
        ok, _, stderr = gen_secrets(secrets_file, force=force)
        if not ok:
            raise SddcError(f"Failed to generate secrets: {stderr.strip()}")
        click.echo(f"Secrets saved to {secrets_file}")

    # Step 2: Generate base configs
    base_dir = build_dir / "base"
    base_dir.mkdir(parents=True, exist_ok=True)

    click.echo("Generating base Talos configs...")
    if kube_ver:
        click.echo(f"  pinning Kubernetes {kube_ver}")
    ok, _, stderr = gen_config(
        k8s["cluster_name"],
        f"https://{k8s['vip']}:{k8s['api_port']}",
        str(base_dir),
        str(secrets_file),
        kubernetes_version=kube_ver,
    )
    if not ok:
        raise SddcError(f"Failed to generate base configs: {stderr.strip()}")

    # Step 3: Read base configs
    cp_base = (base_dir / "controlplane.yaml").read_text()
    worker_base = (base_dir / "worker.yaml").read_text()

    # Step 4: Per-VM customization. Role MUST come from config
    # membership, not a name prefix - e.g. dap-staging's control-plane
    # VMs are "k8s-dap-control-*", which a "k8s-control" prefix check
    # silently misclassifies as workers (no CA → apid can't sign certs
    # → pre-bootstrap trustd/VIP deadlock).
    cp_names = control_plane_names(config)
    all_vms = config["vms"]["control_plane"] + config["vms"]["workers"]

    for vm in all_vms:
        vm_name = vm["name"]
        is_cp = vm_name in cp_names
        base_content = cp_base if is_cp else worker_base

        click.echo(f"Generating config for {vm_name} ({vm['ip']})...")

        # Handle multi-document YAML (talosctl generates comments + --- separator).
        # Use next() over a generator with an explicit error so a future
        # talosctl version that emits an empty/comments-only file doesn't
        # silently IndexError - we want to know what blew up.
        base = next(yaml.safe_load_all(base_content), None)
        if not isinstance(base, dict):
            raise SddcError(
                f"talosctl gen config produced unexpected output for {vm_name}: "
                f"first YAML doc is {type(base).__name__}, expected dict. "
                "Check talosctl version compatibility (Talos 1.13+ format)."
            )

        # Customize machine network
        base.setdefault("machine", {})
        base["machine"]["network"] = {
            "hostname": vm_name,
            "interfaces": [
                {
                    "deviceSelector": {"busPath": "0*"},
                    "addresses": [f"{vm['ip']}/24"],
                    "routes": [{"network": "0.0.0.0/0", "gateway": config["cluster"]["gateway"]}],
                    "dhcp": False,
                }
            ],
            "nameservers": [config["cluster"]["dns"]],
        }

        # The cluster nameserver can't resolve the lab-local *.sddc.info
        # names (registry/orchestrator/portal); without this, containerd
        # on the nodes ImagePullBackOffs every NEO/portal image. Pin them
        # in /etc/hosts via Talos. Empty (key omitted) for lab-current.
        ehe = _talos_extra_host_entries(config)
        if ehe:
            base["machine"]["network"]["extraHostEntries"] = ehe

        # Trust the DAP registry CA so containerd can pull NEO/portal
        # images over TLS (DNS alone -> x509 unknown-authority). Omitted
        # for lab-current (no CA file / registry IP).
        reg = _dap_registries_config(config, _get_cluster(ctx))
        if reg:
            base["machine"]["registries"] = reg

        # Add VIP for control plane
        if is_cp:
            base["machine"]["network"]["interfaces"][0]["vip"] = {"ip": k8s["vip"]}

        # DRBD kernel modules
        base["machine"]["kernel"] = {
            "modules": [
                {"name": "drbd", "parameters": ["usermode_helper=disabled"]},
                {"name": "drbd_transport_tcp"},
            ]
        }

        # Disable kube-proxy (Cilium replaces it)
        base.setdefault("cluster", {})
        base["cluster"]["proxy"] = {"disabled": True}

        # Set CNI to none (Cilium deployed separately)
        base["cluster"]["network"] = base["cluster"].get("network", {})
        base["cluster"]["network"]["cni"] = {"name": "none"}

        # Time servers: mgmt host (chrony) is authoritative in airgap mode.
        # Public NTP is intentionally NOT listed - etcd refuses to start
        # if time-sync attempts hit a hard timeout, and an offline mgmt
        # host has no business chasing time.google.com first.
        gateway = config["cluster"]["gateway"]
        base["machine"]["time"] = {"servers": [gateway]}

        # No `machine.registries.mirrors` - Talos pulls from the on-node
        # content store (populated by `sddc talos image-import --bundle`
        # / `sddc talos pre-pull`) and falls back to the upstream
        # registry only if the seed missed an image. The legacy
        # docker-registry:2 mirror was removed in the v1.13 uplift.

        customized = yaml.dump(base, default_flow_style=False)

        output_path = build_dir / f"{vm_name}.yaml"
        output_path.write_text(customized)
        click.echo(f"  -> {output_path}")

    click.echo(f"\n{len(all_vms)} configs generated in {build_dir}")

    # Copy talosconfig and inject CP endpoints
    # (talosctl gen config creates empty endpoints [], which breaks cluster commands)
    talosconfig_src = base_dir / "talosconfig"
    if talosconfig_src.exists():
        talosconfig_dst = build_dir / "talosconfig"
        tc_data = yaml.safe_load(talosconfig_src.read_text())
        # Inject CP endpoints (talosctl gen config creates empty endpoints [])
        cp_ips = [vm["ip"] for vm in config["vms"]["control_plane"]]
        for ctx_name, ctx_data in tc_data.get("contexts", {}).items():
            ctx_data["endpoints"] = cp_ips
        talosconfig_dst.write_text(yaml.dump(tc_data, default_flow_style=False))
        click.echo(f"Talosconfig saved to {talosconfig_dst}")

    # Step 5 (optional): validate every generated config before any VM
    # is created. Gates the pinned Talos/k8s pair (plan Phase 2).
    if validate_only:
        click.echo("\nValidating generated configs (talosctl validate --mode metal)...")
        failures = []
        for vm in all_vms:
            cfg_path = build_dir / f"{vm['name']}.yaml"
            ok, _, stderr = validate_config(cfg_path, mode="metal")
            mark = "PASS" if ok else "FAIL"
            click.echo(f"  [{mark}] {vm['name']}")
            if not ok:
                failures.append((vm["name"], stderr.strip()[:300]))
        if failures:
            detail = "; ".join(f"{n}: {e}" for n, e in failures)
            raise SddcError(f"talosctl validate failed for {len(failures)} config(s) - {detail}")
        click.echo(f"All {len(all_vms)} configs valid.")


@talos.command(name="create-vms")
@click.pass_context
def create_vms(ctx):
    """Create and launch Talos VMs on Incus cluster.

    \b
    Each VM gets a deterministic MAC address derived from its
    configured static IP (52:54:00:<a>:<b>:<c> where a.b.c are the
    last three octets of the IP). A matching dnsmasq dhcp-host
    reservation is written so the VM lands on its configured IP from
    the first DHCP lease - no maintenance-mode IP scraping needed.
    """
    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    alias = _image_alias(_cluster_arg(ctx))
    storage_pool = config["incus"]["storage_pool"]
    all_vms = config["vms"]["control_plane"] + config["vms"]["workers"]

    # Land dnsmasq reservations FIRST so the very first DHCPDISCOVER
    # from each VM hits the static lease. If we wrote them after the
    # VM start, dnsmasq would already have handed out dynamic IPs in
    # the configured range and the reservation only takes over on
    # lease renewal - which Talos doesn't do quickly. Also purge any
    # stale dynamic leases for these MACs so a re-run picks up the
    # reservations cleanly.
    click.echo("Landing dnsmasq reservations BEFORE VM start...")
    _write_dnsmasq_reservations(all_vms)
    _purge_stale_vm_leases([_vm_mac(vm["ip"]) for vm in all_vms])

    click.echo("Creating Talos VMs...")

    for vm in all_vms:
        name = vm["name"]
        host = vm["host"]
        cpu = vm["cpu"]
        memory = vm["memory"]
        disk = vm["disk"]
        mac = _vm_mac(vm["ip"])

        ok, stdout, _ = incus_cmd(["list", "--format", "json", name], timeout=10)
        if ok:
            instances = json.loads(stdout)
            if instances:
                status = instances[0].get("status", "unknown")
                if status == "Running":
                    click.echo(f"  {name} already running ({mac} → {vm['ip']})")
                    continue
                else:
                    click.echo(f"  {name} exists but {status}, starting...")
                    incus_cmd(["start", name], timeout=30)
                    continue

        click.echo(f"  Creating {name} on {host} (cpu={cpu}, mem={memory}, disk={disk}, mac={mac})...")

        # Use `init` rather than `launch` so the MAC + apply_quota are
        # set on a stopped VM before the first boot. That way DHCP sees
        # the deterministic MAC on the very first lease attempt.
        #
        # Retry-on-DRBD-sync: the LINSTOR Incus driver's "clone resource
        # definition" call fails with "Cannot clone resource-definition,
        # because we have a non-UpToDate DRBD device" when the source
        # image volume is mid-sync (right after import-image). Sync
        # finishes on its own - we just retry every 30s for up to 5 min.
        init_args = [
            "init",
            alias,
            name,
            "--vm",
            "--storage",
            storage_pool,
            "-p",
            "default",
            "-p",
            "bridged-mgmt",
            "-c",
            "security.secureboot=false",
            "-c",
            f"limits.cpu={cpu}",
            "-c",
            f"limits.memory={memory}",
            "-c",
            "boot.autostart=true",
            "-c",
            f"volatile.eth0.hwaddr={mac}",
            "--target",
            host,
        ]
        # Transient LINSTOR/Incus clone races right after `import-image`:
        # - "non-UpToDate": source image's DRBD device still syncing.
        # - "cloning resource definition" / "client.ApiCallError": the
        # Incus LINSTOR driver couldn't parse a (transient) LINSTOR
        # controller response while the image resource-definition is
        # still being created. Both clear on their own - retry.
        transient = ("non-UpToDate", "cloning resource definition", "ApiCallError")
        deadline = time.time() + 600
        while True:
            ok, _, stderr = incus_cmd(init_args, timeout=60)
            if ok:
                break
            err = stderr.strip()
            if any(t in err for t in transient) and time.time() < deadline:
                click.echo("    ...LINSTOR image clone not ready, waiting 30s...")
                time.sleep(30)
                continue
            raise SddcError(f"Failed to init {name}: {err}")

        # Set root disk size + apply_quota so the LINSTOR driver resizes
        # the volume on first boot rather than presenting the image's
        # original ~10 GB. Setting these before the first start means
        # we don't need a stop/start cycle later.
        ok, _, stderr = incus_cmd(
            ["config", "device", "set", name, "root", f"size={disk}"],
            timeout=10,
        )
        if not ok:
            click.echo(f"  WARNING: Failed to set disk size: {stderr.strip()}")
        incus_cmd(
            ["config", "set", name, "volatile.root.apply_quota", "true"],
            timeout=10,
        )

        ok, _, stderr = incus_cmd(["start", name], timeout=120)
        if not ok:
            raise SddcError(f"Failed to start {name}: {stderr.strip()}")

        click.echo(f"  {name} created ({disk} disk, mac={mac} → {vm['ip']})")

    click.echo(f"\n{len(all_vms)} VMs created.")


@talos.command(name="apply-configs")
@click.pass_context
def apply_configs(ctx):
    """Apply Talos machine configs to all VMs.

    \b
    Targets each VM's configured static IP directly: `create-vms` set up
    a deterministic MAC + matching dnsmasq dhcp-host reservation, so
    VMs receive their configured IP from the first DHCP lease. The
    legacy maintenance-mode lease-scraping path was removed when the
    Talos v1.13 image lifecycle landed.
    """
    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    all_vms = config["vms"]["control_plane"] + config["vms"]["workers"]

    cl = _cluster_arg(ctx)
    build_dir = cluster_build_dir(cl)
    tc = cluster_talosconfig(cl)

    click.echo("Waiting for VMs to boot...")
    time.sleep(30)

    click.echo("Applying machine configs...")
    for vm in all_vms:
        name = vm["name"]
        target_ip = vm["ip"]
        config_path = build_dir / f"{name}.yaml"

        if not config_path.exists():
            raise SddcError(f"Config not found: {config_path}")

        # Idempotent fast-path: a node configured on a prior run answers
        # the SECURED Talos API (cluster certs). If so, the config is
        # already on it - skip without touching it.
        sok, _, _ = version(target_ip, talosconfig=tc)
        if sok and tc:
            click.echo(f"  {name} already configured (secured API up) - skipping")
            continue

        # Otherwise apply (insecure / maintenance mode). A node that was
        # configured on a prior run but is still installing/rebooting
        # refuses :50000 with "connection refused"/Unavailable - that is
        # NOT fatal: retry with backoff, and after the deadline make a
        # final secured probe before giving up.
        click.echo(f"  Applying config to {name} ({target_ip})...")
        transient = ("connection refused", "Unavailable", "transport:", "i/o timeout", "no route to host")
        deadline = time.time() + 180
        applied = False
        while True:
            ok, _, stderr = apply_config(target_ip, config_path, insecure=True, talosconfig=tc)
            if ok:
                click.echo(f"  {name} configured")
                applied = True
                break
            err = stderr.strip()
            # Already configured (secured) - insecure apply is rejected
            # with "tls: certificate required". Idempotent success.
            if "certificate required" in err:
                click.echo(f"  {name} already configured (secured mode) - skipping")
                applied = True
                break
            if any(t in err for t in transient) and time.time() < deadline:
                click.echo(f"    {name} not reachable yet (installing/rebooting), retrying in 20s...")
                time.sleep(20)
                continue
            # Deadline hit on a transient error. Distinguish:
            # - secured API up → already configured, skip.
            # - host pings at its CONFIGURED static IP but the
            # maintenance API is gone → the config WAS applied on a
            # prior run and the node is sitting pre-bootstrap (apid
            # can't sign its CSR until `talos bootstrap` inits etcd).
            # That is NOT fatal - the pipeline must advance to
            # bootstrap, which breaks the deadlock. Proceed.
            sok2, _, _ = version(target_ip, talosconfig=tc)
            if sok2 and tc:
                click.echo(f"  {name} came up configured (secured API) - skipping")
                applied = True
                break
            if _host_pingable(target_ip):
                click.echo(
                    f"  {name} reachable at its configured static IP but apid is "
                    "pre-bootstrap - config already applied; proceeding to bootstrap."
                )
                applied = True
                break
            raise SddcError(f"Failed to apply config to {name} ({target_ip}): {err}")
        if not applied:
            raise SddcError(f"Failed to apply config to {name} ({target_ip})")

    click.echo("\nWaiting for VMs to apply configs and reboot...")
    time.sleep(30)

    # Verify VMs came up on static IPs
    click.echo("Verifying static IP connectivity...")
    for vm in all_vms:
        ok, _, _ = version(vm["ip"], talosconfig=tc)
        status = "reachable" if ok else "not yet reachable"
        click.echo(f"  {vm['name']} ({vm['ip']}): {status}")

    click.echo("All configs applied")


@talos.command(name="bootstrap")
@click.pass_context
def bootstrap_k8s(ctx):
    """Bootstrap Kubernetes on first control plane node."""
    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    cp_nodes = config["vms"]["control_plane"]
    all_vms = cp_nodes + config["vms"]["workers"]
    cp_ips = [n["ip"] for n in cp_nodes]

    first_cp = cp_nodes[0]
    first_cp_ip = first_cp["ip"]

    cl = _cluster_arg(ctx)
    build_dir = cluster_build_dir(cl)
    talosconfig_path = build_dir / "talosconfig"

    # Update talosconfig with CP endpoints before bootstrap
    # (talosctl gen config creates empty endpoints, which prevents cluster commands).
    # Default cluster: merge into ~/.talos/config (legacy behavior so bare
    # `talosctl` keeps working for the live cluster). Non-default cluster:
    # NEVER pollute the default config - operate directly on the isolated
    # per-cluster talosconfig instead.
    click.echo("Configuring talosctl endpoints...")
    if cl is None:
        if talosconfig_path.exists():
            config_merge(talosconfig_path)
        config_endpoint(cp_ips)
        tc = None
    else:
        tc = str(talosconfig_path)
        config_endpoint(cp_ips, talosconfig=tc)

    # Check if already bootstrapped - precise STATE/HEALTH parse, NOT a
    # loose "Running" substring (which matches "Running pre state" on an
    # un-bootstrapped etcd and skips the real `talosctl bootstrap`).
    ok, stdout, _ = service(first_cp_ip, "etcd", talosconfig=tc)
    if ok and _etcd_running(stdout):
        click.echo("Kubernetes already bootstrapped (etcd Running/OK)")
    else:
        click.echo(f"Waiting for Talos API on {first_cp['name']} ({first_cp_ip})...")
        deadline = time.time() + 300
        api_ready = False
        while time.time() < deadline:
            ok, _, _ = version(first_cp_ip, talosconfig=tc)
            if ok:
                api_ready = True
                break
            time.sleep(10)

        if not api_ready:
            raise SddcError(f"Talos API not ready on {first_cp_ip}")

        # Bootstrap (also handles re-bootstrap after CP reboot before etcd started)
        click.echo(f"Bootstrapping Kubernetes on {first_cp['name']}...")
        ok, _, stderr = bootstrap(first_cp_ip, talosconfig=tc)

        if not ok:
            if "already initialized" in stderr or "already running" in stderr:
                click.echo("Cluster already bootstrapped")
            else:
                raise SddcError(
                    f"Bootstrap failed: {stderr.strip()}\n"
                    "If the CP node was rebooted before etcd started,\n"
                    "re-run this command to retry bootstrap."
                )
        else:
            click.echo("Bootstrap initiated")

    click.echo("Waiting for cluster health (timeout: 600s)...")
    deadline = time.time() + 600
    healthy = False

    while time.time() < deadline:
        ok, _, _ = health(cp_ips, cp_ips, wait_timeout="30s", talosconfig=tc)
        if ok:
            healthy = True
            break
        elapsed = int(600 - (deadline - time.time()))
        click.echo(f"  Health check pending... ({elapsed}s elapsed)")
        time.sleep(15)

    if not healthy:
        click.echo("WARNING: Cluster health check did not pass")
        click.echo("This may be expected before CNI (Cilium) is deployed")

    # Retrieve kubeconfig (per-cluster path for non-default clusters so the
    # parallel cluster never overwrites ~/.kube/config of the live one).
    click.echo("Retrieving kubeconfig...")
    kubeconfig_path = cluster_kubeconfig(cl)
    kubeconfig_path.parent.mkdir(parents=True, exist_ok=True)

    ok, _, stderr = get_kubeconfig(first_cp_ip, kubeconfig_path, talosconfig=tc)
    if not ok:
        raise SddcError(f"Failed to get kubeconfig: {stderr.strip()}")
    click.echo(f"Kubeconfig saved to {kubeconfig_path}")

    config_node([vm["ip"] for vm in all_vms], talosconfig=tc)

    # Quick K8s check (against THIS cluster's kubeconfig, not the ambient one)
    click.echo("\nVerifying kubectl access...")
    try:
        result = subprocess.run(
            ["kubectl", "get", "nodes", "-o", "wide"],
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "KUBECONFIG": str(kubeconfig_path)},
        )
        if result.returncode == 0:
            click.echo(result.stdout)
        else:
            click.echo("WARNING: kubectl not yet working (expected before CNI deployment)")
    except subprocess.TimeoutExpired:
        click.echo("WARNING: kubectl timed out (expected before CNI deployment)")

    click.echo("Kubernetes bootstrap complete")


@talos.command(name="pin-host-entries")
@click.pass_context
def pin_host_entries(ctx):
    """Make every running node able to pull from the DAP registry (idempotent).

    \b
    Patches the live machineconfig with BOTH halves of node->registry
    reachability: machine.network.extraHostEntries (so containerd can
    resolve registry.sddc.info) and machine.registries.config (so it
    trusts the sddc-dap CA - DNS alone yields x509 unknown-authority).
    `generate-configs` bakes the same for fresh builds, but
    `apply-configs` deliberately skips already-configured nodes, so this
    is how an already-up cluster (e.g. mid-install) gets it. Uses
    `--mode=no-reboot` (both are runtime-applied); re-runnable - the
    patch is declarative. Refuses lab-current; a no-op for any cluster
    without DAP metallb IPs.
    """
    cluster = _get_cluster(ctx)
    if cluster == "lab-current":
        raise SddcError("Refusing to patch 'lab-current' (the live cluster).")

    config = load_cluster_config(_get_config_dir(ctx), cluster)
    ops = _dap_node_patch_ops(config, cluster)
    if not ops:
        click.echo(f"No DAP registry access to pin for '{cluster}' (no metallb DAP IPs) - nothing to do.")
        return

    patch = json.dumps(ops)
    tc = cluster_talosconfig(_cluster_arg(ctx))
    all_vms = config["vms"]["control_plane"] + config["vms"]["workers"]

    bits = []
    if any(o["path"] == "/machine/network/extraHostEntries" for o in ops):
        bits.append("DNS extraHostEntries")
    if any(o["path"] == "/machine/registries" for o in ops):
        bits.append("registry CA trust")
    click.echo(f"Pinning DAP registry access ({' + '.join(bits)}) on {len(all_vms)} node(s)...")

    failures = []
    for vm in all_vms:
        name, ip = vm["name"], vm["ip"]
        ok, _, stderr = talosctl_cmd(
            ["patch", "machineconfig", "--nodes", ip, "--mode", "no-reboot", "--patch", patch],
            timeout=60,
            talosconfig=tc,
        )
        if ok:
            click.echo(f"  [OK]   {name} ({ip})")
        else:
            err = (stderr or "").strip()[:200]
            click.echo(f"  [FAIL] {name} ({ip}): {err}")
            failures.append(name)

    if failures:
        raise SddcError(f"pin-host-entries failed on {len(failures)} node(s): {', '.join(failures)}")
    click.echo("All nodes patched - containerd can now resolve the DAP registry/hosts.")
