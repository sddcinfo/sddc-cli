"""Linstor/DRBD storage management commands for IncusOS."""

import json
import time

import click

from sddc.config import load_cluster_config, load_nodes
from sddc.output import SddcError
from sddc.tools.incus import incus_api, incus_cmd
from sddc.tools.linstor import build_wipe_plan as _build_wipe_plan  # re-export


def _get_config_dir(ctx):
    return ctx.obj.config_dir if hasattr(ctx.obj, "config_dir") else None


def _controller_exec(args, timeout=30):
    """Run a command inside the linstor-controller container."""
    return incus_cmd(["exec", "linstor-controller", "--"] + args, timeout=timeout)


def _linstor_ctl(args, timeout=30):
    """Run a linstor CLI command inside the controller container."""
    return _controller_exec(["linstor"] + args, timeout=timeout)


@click.group()
def linstor():
    """Linstor/DRBD distributed storage commands."""
    pass


@linstor.command(name="install-app")
@click.pass_context
def install_app(ctx):
    """Install incus-linstor application on all IncusOS nodes."""
    config_dir = _get_config_dir(ctx)
    nodes = load_nodes(config_dir)

    skipped = []
    for node in nodes:
        click.echo(f"[{node.os_hostname}] Installing incus-linstor application...")
        # Check if already installed. None response = node unreachable; skip it
        # rather than aborting - a partially-built cluster (e.g. one node out
        # for repair) should still get the rest of the fleet configured.
        r = incus_api(node.os_ip, "/os/1.0/applications/incus-linstor")
        if r is None:
            click.echo(f"  WARNING: {node.os_hostname} unreachable, skipping")
            skipped.append(node.os_hostname)
            continue
        if r.get("metadata", {}).get("state", {}).get("initialized"):
            ver = r["metadata"]["state"].get("version", "?")
            click.echo(f"  Already installed (version {ver})")
            continue

        ok, _, stderr = incus_cmd(
            ["admin", "os", "application", "add", "incus-linstor", "--target", node.os_hostname],
            timeout=120,
        )
        if ok:
            click.echo("  Installed successfully")
        else:
            click.echo(f"  WARNING: {stderr.strip()[:200]}", err=True)
    if skipped:
        click.echo(f"\nNote: skipped {len(skipped)} unreachable node(s): {', '.join(skipped)}")


def _print_wipe_plan(plan):
    """Print the device wipe plan in human-readable form."""
    click.echo("=" * 72)
    click.echo("DEVICE WIPE PLAN - destructive operation")
    click.echo("=" * 72)
    for entry in plan:
        click.echo(f"  Node {entry['node']}:")
        if not entry["drives"]:
            click.echo("    (no unassigned NVMe drives - would skip)")
            continue
        for d in entry["drives"]:
            unsafe = " [UNEXPECTED-SIGNATURE]" if d.get("warning") else ""
            click.echo(f"    /dev/disk/by-id/{d['id'].split('/')[-1]}  ({d['size_gb']:.0f} GB){unsafe}")
            if d.get("warning"):
                click.echo(f"      ↳ {d['warning']}")
    click.echo("=" * 72)


@linstor.command(name="prepare-storage")
@click.option(
    "--yes-i-know-this-wipes",
    "confirmed",
    is_flag=True,
    help="Confirm that this will WIPE every unassigned NVMe drive on every targeted node.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Proceed even if a target drive has unexpected existing signatures (mounted FS, foreign ZFS labels).",
)
@click.pass_context
def prepare_storage(ctx, confirmed, force):
    """Wipe NVMe drives, create ZFS pools, and linstor volumes on all nodes.

    \b
    Safety: prints the full per-node device plan first and refuses to
    proceed without --yes-i-know-this-wipes. Drives are identified by
    /dev/disk/by-id/ paths so renumbering between boots can't shift the
    target. Drives with unexpected existing signatures (mounted FS,
    foreign ZFS labels, etc.) are flagged and require --force to wipe.
    """
    config_dir = _get_config_dir(ctx)
    nodes = load_nodes(config_dir)
    config = load_cluster_config(config_dir)
    linstor_cfg = config.get("linstor", {})
    zfs_pool = linstor_cfg.get("zfs_pool", "nvme")
    zfs_volume = linstor_cfg.get("zfs_volume", "linstor")

    plan, ready_nodes = _build_wipe_plan(nodes, zfs_pool)

    if ready_nodes:
        for node in ready_nodes:
            click.echo(f"[{node.os_hostname}] NVMe pool '{zfs_pool}' with linstor volume already exists - skipped")

    actionable = [entry for entry in plan if entry.get("drives")]
    if not actionable:
        click.echo("Nothing to do - all targeted nodes already have a prepared linstor pool.")
        return

    _print_wipe_plan(plan)

    has_warnings = any(d.get("warning") for entry in plan for d in entry["drives"])
    if has_warnings and not force:
        raise SddcError(
            "Refusing to wipe drives with unexpected existing signatures. "
            "Inspect the [UNEXPECTED-SIGNATURE] entries above and pass --force "
            "if you really want to proceed."
        )

    if not confirmed:
        raise SddcError(
            "Pass --yes-i-know-this-wipes to proceed. The plan above will WIPE "
            "every listed NVMe drive - this is destructive and irrecoverable."
        )

    # From here on, mirror the original sequential wipe → pool create →
    # volume create flow. Wipes are kept SERIAL even though we could
    # parallelise: a wrong target with parallel fan-out destroys data
    # on multiple nodes before the operator can hit ^C.
    for entry in plan:
        if not entry.get("drives"):
            continue
        node = next(n for n in nodes if n.os_hostname == entry["node"])
        click.echo(f"[{node.os_hostname}] Preparing NVMe storage...")

        r = incus_api(node.os_ip, "/os/1.0/system/storage")
        state = r.get("metadata", {}).get("state", {})
        existing_config = r.get("metadata", {}).get("config", {})
        nvme_drives = [d["id"] for d in entry["drives"]]

        # Wipe each NVMe drive (using expect for interactive prompt)
        for drive_id in nvme_drives:
            click.echo(f"  Wiping {drive_id.split('/')[-1]}...")
            ok, _, stderr = incus_cmd(
                ["admin", "os", "system", "storage", "wipe-drive", "--target", node.os_hostname],
                timeout=30,
            )
            # wipe-drive has interactive prompt, fall back to expect
            import subprocess

            result = subprocess.run(
                [
                    "/usr/bin/expect",
                    "-c",
                    f"spawn incus admin os system storage wipe-drive "
                    f"--target {node.os_hostname} "
                    f"-d {json.dumps(json.dumps({'id': drive_id}))} ;"
                    f'expect "(yes/no)" {{ send "yes\\r"; exp_continue }} eof ;'
                    f"wait",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode != 0:
                click.echo(f"  WARNING: Wipe may have failed: {result.stderr[:200]}")

        # Create NVMe pool
        click.echo(f"  Creating ZFS pool '{zfs_pool}'...")
        pool_payload = {
            "config": {
                "scrub_schedule": existing_config.get("scrub_schedule", "0 4 * * 0"),
                "pools": [
                    {
                        "name": zfs_pool,
                        "type": "zfs-raid0",
                        "devices": nvme_drives,
                    }
                ],
            }
        }
        r = incus_api(node.os_ip, "/os/1.0/system/storage", method="PUT", payload=pool_payload)
        if r is None or r.get("error_code", 0) != 0:
            err = r.get("error", "unknown") if r else "no response"
            click.echo(f"  ERROR: Pool creation failed: {err}", err=True)
            continue
        click.echo(f"  ZFS pool '{zfs_pool}' created with {len(nvme_drives)} drives")

        click.echo("  Creating linstor volume...")
        ok, _, stderr = incus_cmd(
            [
                "admin",
                "os",
                "system",
                "storage",
                "create-volume",
                "--target",
                node.os_hostname,
                "-d",
                json.dumps({"pool": zfs_pool, "name": zfs_volume, "use": "linstor"}),
            ],
            timeout=30,
        )
        if not ok:
            click.echo(f"  WARNING: Volume creation issue: {stderr.strip()[:200]}")
        else:
            click.echo(f"  Linstor volume created on '{zfs_pool}'")


@linstor.command(name="enable-satellites")
@click.option("--workers", "max_workers", default=4, type=int, help="Max parallel API calls (default 4).")
@click.pass_context
def enable_satellites(ctx, max_workers):
    """Enable linstor satellite service on all IncusOS nodes.

    \b
    Parallelised across nodes - this is a non-destructive config write
    (PUT /os/1.0/services/linstor), so the only failure mode is a
    failed call which we log and continue past. Per-node failures are
    summarised at the end and produce a non-zero exit.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    config_dir = _get_config_dir(ctx)
    nodes = load_nodes(config_dir)

    def _enable_one(node):
        listen_addr = f"{node.os_ip}:3366"
        r = incus_api(
            node.os_ip,
            "/os/1.0/services/linstor",
            method="PUT",
            payload={"config": {"enabled": True, "listen_address": listen_addr}},
        )
        if r and r.get("error_code", 0) == 0:
            return node.os_hostname, True, listen_addr
        err = r.get("error", "unknown") if r else "no response"
        return node.os_hostname, False, err

    failures = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for fut in as_completed([pool.submit(_enable_one, n) for n in nodes]):
            host, ok, detail = fut.result()
            if ok:
                click.echo(f"[{host}] Satellite enabled (listen {detail})")
            else:
                click.echo(f"[{host}] WARNING: {detail}", err=True)
                failures.append(host)

    if failures:
        raise SddcError(f"enable-satellites failed on: {failures}")


CONTROLLER_IMAGE_ALIAS = "sddc/linstor-controller"
CONTROLLER_DATA_VOLUME = "linstor-controller-data"
# IncusOS's default storage pool is "local" (created by apply_defaults
# during install). Earlier this was hard-coded to "default" which
# doesn't exist on IncusOS clusters, so deploy-controller errored on
# every fresh setup with "Storage pool not found".
CONTROLLER_DATA_POOL = "local"
CONTROLLER_DATA_MOUNT = "/var/lib/linstor"


@linstor.command(name="build-controller-image")
@click.option(
    "--alias",
    "image_alias",
    default=CONTROLLER_IMAGE_ALIAS,
    help="Local Incus image alias to publish under.",
)
@click.option(
    "--rebuild",
    is_flag=True,
    help="Rebuild even if the alias already exists.",
)
@click.pass_context
def build_controller_image(ctx, image_alias, rebuild):
    """Build a Debian 13 Incus image with linstor-controller pre-installed.

    \b
    This is the *only* command in the LINSTOR pipeline that reaches the
    LINBIT package archive (packages.linbit.com). Once it has run and
    published the local image, every subsequent `deploy-controller`
    runs without internet - the apt-blob it used to invoke at deploy
    time has been ripped out.

    \b
    Bakes in:
      - linstor-controller + linstor-client from the LINBIT trixie/misc repo
      - linstor.toml configured for the H2 file backend at
        /var/lib/linstor/linstor (LINSTOR 1.34 forward-compat - etcd
        backend is being removed)
      - linstor-controller systemd unit enabled but NOT started
        (deploy-controller starts it after attaching the data volume)
    """
    ok, stdout, _ = incus_cmd(["image", "list", "--format", "json", image_alias], timeout=10)
    if ok and stdout.strip():
        try:
            existing = json.loads(stdout)
        except json.JSONDecodeError:
            existing = []
        if existing and not rebuild:
            click.echo(f"Image alias '{image_alias}' already exists. Pass --rebuild to recreate.")
            return

    builder = "linstor-controller-builder"
    incus_cmd(["delete", "--force", builder], timeout=30)

    click.echo(f"Launching builder container ({builder}) on Debian 13...")
    ok, _, stderr = incus_cmd(
        ["launch", "images:debian/13", builder, "-c", "limits.cpu=2", "-c", "limits.memory=2GB"],
        timeout=120,
    )
    if not ok:
        raise SddcError(f"Failed to launch builder: {stderr.strip()}")

    try:
        click.echo("  Waiting for builder networking...")
        time.sleep(10)

        click.echo("  Installing LINBIT packages (this is the one online step)...")
        install_script = (
            "set -e && "
            "apt-get update -qq && "
            "apt-get install -y -qq ca-certificates curl gnupg && "
            "curl -fsSL https://packages.linbit.com/package-signing-pubkey.asc "
            "| gpg --dearmor -o /usr/share/keyrings/linbit.gpg && "
            "echo 'deb [signed-by=/usr/share/keyrings/linbit.gpg] "
            "https://packages.linbit.com/public trixie misc' "
            "> /etc/apt/sources.list.d/linbit.list && "
            "apt-get update -qq && "
            "apt-get install -y -qq linstor-controller linstor-client && "
            "mkdir -p /etc/linstor && "
            "cat > /etc/linstor/linstor.toml <<'TOML'\n"
            "# LINSTOR controller config - file/H2 backend (1.34 forward-compat).\n"
            "[db]\n"
            '  user = "linstor"\n'
            '  password = "linstor"\n'  # sddc-precommit: ignore
            '  connection_url = "jdbc:h2:/var/lib/linstor/linstor"\n'
            "TOML\n"
            "systemctl enable linstor-controller && "
            "systemctl disable --now linstor-controller || true && "
            "apt-get clean && rm -rf /var/lib/apt/lists/*"
        )
        ok, _, stderr = incus_cmd(
            ["exec", builder, "--", "bash", "-c", install_script],
            timeout=600,
        )
        if not ok:
            raise SddcError(f"LINBIT install failed: {stderr.strip()[-400:]}")

        click.echo("  Stopping builder for image publish...")
        incus_cmd(["stop", "--force", builder], timeout=60)

        if rebuild:
            incus_cmd(["image", "delete", image_alias], timeout=15)

        click.echo(f"  Publishing as alias {image_alias}...")
        ok, _, stderr = incus_cmd(
            [
                "publish",
                builder,
                "--alias",
                image_alias,
                "description=LINSTOR controller (Debian 13, file backend, sddc-cli build)",
            ],
            timeout=300,
        )
        if not ok:
            raise SddcError(f"Failed to publish image: {stderr.strip()}")
    finally:
        click.echo(f"  Removing builder {builder}...")
        incus_cmd(["delete", "--force", builder], timeout=60)

    click.echo(f"\nLINSTOR controller image published: {image_alias}")
    click.echo(f"Next: 'sddc linstor deploy-controller' will launch from {image_alias}.")


def _ensure_controller_data_volume(volume_name: str, pool: str, leader_host: str) -> None:
    """Make sure the persistent /var/lib/linstor volume exists on the leader.

    Idempotent. Creates a custom Incus filesystem volume on the named
    pool if it doesn't already exist. This volume must NOT live on a
    LINSTOR-backed pool (chicken-and-egg) - `default` (the local ZFS
    pool the leader already has) is the right place.
    """
    ok, stdout, _ = incus_cmd(
        ["storage", "volume", "list", pool, "--format", "json", f"name={volume_name}"],
        timeout=15,
    )
    if ok and stdout.strip():
        try:
            existing = json.loads(stdout)
        except json.JSONDecodeError:
            existing = []
        for entry in existing:
            if entry.get("name") == volume_name and entry.get("type") == "custom":
                return
    ok, _, stderr = incus_cmd(
        ["storage", "volume", "create", pool, volume_name, "--target", leader_host],
        timeout=30,
    )
    if not ok:
        raise SddcError(f"Failed to create persistent data volume {pool}/{volume_name}: {stderr.strip()}")


@linstor.command(name="deploy-controller")
@click.option(
    "--image-alias",
    default=CONTROLLER_IMAGE_ALIAS,
    help="Local Incus image alias to launch from (built via build-controller-image).",
)
@click.option(
    "--data-pool",
    default=CONTROLLER_DATA_POOL,
    help="Incus storage pool to host the persistent /var/lib/linstor volume.",
)
@click.option(
    "--data-volume",
    default=CONTROLLER_DATA_VOLUME,
    help="Persistent Incus volume name for /var/lib/linstor.",
)
@click.pass_context
def deploy_controller(ctx, image_alias, data_pool, data_volume):
    """Deploy LINSTOR Controller from the prebuilt local image.

    \b
    Refuses to start unless a persistent disk device is attached to
    /var/lib/linstor - the H2 file-backend database lives there, and a
    container rebuild without the volume mapped would silently lose
    every node, resource, and storage-pool record. We use a dedicated
    Incus custom filesystem volume on the leader's local pool so a
    container delete + relaunch (with the same volume) preserves the
    database byte-for-byte.

    \b
    Prerequisite: 'sddc linstor build-controller-image' must have run
    first to publish the local Debian 13 + linstor-controller image.
    """
    config_dir = _get_config_dir(ctx)
    nodes = load_nodes(config_dir)
    config = load_cluster_config(config_dir)
    linstor_cfg = config.get("linstor", {})

    leader = nodes[0]
    controller_name = linstor_cfg.get("controller_container", "linstor-controller")

    click.echo(f"Deploying LINSTOR Controller on {leader.os_hostname}...")

    ok, stdout, _ = incus_cmd(["image", "list", "--format", "json", image_alias], timeout=10)
    if not ok or not stdout.strip() or json.loads(stdout) == []:
        raise SddcError(
            f"Local Incus image '{image_alias}' not found. Run 'sddc linstor build-controller-image' first."
        )

    _ensure_controller_data_volume(data_volume, data_pool, leader.os_hostname)

    ok, stdout, _ = incus_cmd(["list", "--format", "json", controller_name], timeout=10)
    if ok and stdout.strip():
        instances = json.loads(stdout)
        if instances:
            status = instances[0].get("status", "")
            ok2, dev_stdout, _ = incus_cmd(["config", "device", "show", controller_name], timeout=10)
            if ok2 and "linstor-data" not in dev_stdout:
                raise SddcError(
                    f"Container {controller_name} exists but persistent data device 'linstor-data' "
                    f"is NOT attached. Refusing to start - that would silently use the container's "
                    f"ephemeral root for the LINSTOR database. Delete the container and re-run."
                )
            if status == "Running":
                click.echo(f"  {controller_name} already running with persistent volume attached")
                return
            click.echo(f"  {controller_name} exists but status={status}, starting...")
            incus_cmd(["start", controller_name], timeout=30)
            time.sleep(5)
            return

    click.echo(f"  Initialising {controller_name} from {image_alias}...")
    ok, _, stderr = incus_cmd(
        [
            "init",
            image_alias,
            controller_name,
            "--target",
            leader.os_hostname,
            "-c",
            "limits.cpu=2",
            "-c",
            "limits.memory=2GB",
        ],
        timeout=60,
    )
    if not ok:
        raise SddcError(f"Failed to init container: {stderr.strip()}")

    click.echo(f"  Attaching persistent volume {data_pool}/{data_volume} → {CONTROLLER_DATA_MOUNT}...")
    ok, _, stderr = incus_cmd(
        [
            "config",
            "device",
            "add",
            controller_name,
            "linstor-data",
            "disk",
            f"pool={data_pool}",
            f"source={data_volume}",
            f"path={CONTROLLER_DATA_MOUNT}",
        ],
        timeout=15,
    )
    if not ok:
        raise SddcError(f"Failed to attach data volume: {stderr.strip()}")

    click.echo("  Adding bridged NIC on management network...")
    ok, _, stderr = incus_cmd(
        ["config", "device", "add", controller_name, "eth1", "nic", "nictype=bridged", "parent=mgmt"],
        timeout=10,
    )
    if not ok and "already exists" not in stderr.lower():
        raise SddcError(f"Failed to add bridged NIC: {stderr.strip()}")

    click.echo(f"  Starting {controller_name}...")
    ok, _, stderr = incus_cmd(["start", controller_name], timeout=60)
    if not ok:
        raise SddcError(f"Failed to start container: {stderr.strip()}")

    time.sleep(8)

    controller_ip = linstor_cfg.get("controller_ip", "10.10.1.122")
    gateway = config.get("networks", {}).get("management", {}).get("gateway", "10.10.1.1")
    net_config = f"auto eth1\niface eth1 inet static\n    address {controller_ip}/24\n    gateway {gateway}\n"

    click.echo("  Configuring eth1 + starting linstor-controller...")
    bootstrap = (
        "set -e && "
        "mkdir -p /etc/network/interfaces.d && "
        f"cat > /etc/network/interfaces.d/eth1 <<'NET'\n{net_config}NET\n"
        "ip link set eth1 up || true && "
        f"ip addr add {controller_ip}/24 dev eth1 2>/dev/null || true && "
        f"ip route replace default via {gateway} dev eth1 metric 100 || true && "
        # Permissions + first-run: H2 will create the DB file inside the
        # mounted volume. We just need the dir present + writable.
        "chown -R root:root /var/lib/linstor && "
        "systemctl start linstor-controller"
    )
    ok, _, stderr = _controller_exec(["bash", "-c", bootstrap], timeout=60)
    if not ok:
        raise SddcError(f"Controller bootstrap failed: {stderr.strip()[-300:]}")

    click.echo(f"  LINSTOR Controller running at {controller_ip}:3370 (data on {data_pool}/{data_volume})")

    click.echo("  Configuring Incus linstor driver connection...")
    incus_cmd(
        ["config", "set", f"storage.linstor.controller_connection=http://{controller_ip}:3370"],
        timeout=10,
    )
    click.echo(f"  Incus configured to use controller at {controller_ip}:3370")


@linstor.command(name="register-satellites")
@click.pass_context
def register_satellites(ctx):
    """Register all nodes as satellites with the Linstor controller."""
    config_dir = _get_config_dir(ctx)
    nodes = load_nodes(config_dir)
    config = load_cluster_config(config_dir)
    linstor_cfg = config.get("linstor", {})
    zfs_pool = linstor_cfg.get("zfs_pool", "nvme")
    zfs_volume = linstor_cfg.get("zfs_volume", "linstor")
    pool_name = linstor_cfg.get("storage_pool_name", "nvme-pool")

    click.echo("Registering satellite nodes...")
    for node in nodes:
        # Register the node: satellites listen on the management network.
        ok, stdout, stderr = _linstor_ctl(
            ["node", "create", node.os_hostname, node.os_ip, "--node-type", "Satellite"],
            timeout=30,
        )
        output = stdout + stderr
        if "already exists" in output.lower():
            click.echo(f"  {node.os_hostname}: already registered")
        elif ok or "authenticated" in output.lower():
            click.echo(f"  {node.os_hostname}: registered ({node.os_ip})")
        else:
            click.echo(f"  {node.os_hostname}: WARNING: {output.strip()[:200]}")

    click.echo("  Waiting for satellite connections...")
    time.sleep(5)

    # Create LINSTOR storage pools on each satellite
    click.echo(f"\nCreating LINSTOR storage pools '{pool_name}'...")
    for node in nodes:
        ok, stdout, stderr = _linstor_ctl(
            ["storage-pool", "create", "zfsthin", node.os_hostname, pool_name, f"{zfs_pool}/{zfs_volume}"],
            timeout=30,
        )
        output = stdout + stderr
        if "already exists" in output.lower():
            click.echo(f"  {node.os_hostname}: pool already exists")
        elif ok:
            click.echo(f"  {node.os_hostname}: pool created")
        else:
            click.echo(f"  {node.os_hostname}: WARNING: {output.strip()[:200]}")


@linstor.command(name="create-incus-pool")
@click.pass_context
def create_incus_pool(ctx):
    """Create Incus storage pool backed by Linstor."""
    config_dir = _get_config_dir(ctx)
    nodes = load_nodes(config_dir)
    config = load_cluster_config(config_dir)
    linstor_cfg = config.get("linstor", {})
    incus_cfg = config.get("incus", {})
    pool_name = incus_cfg.get("storage_pool", "linstor-pool")
    storage_pool = linstor_cfg.get("storage_pool_name", "nvme-pool")
    replica_count = linstor_cfg.get("replica_count", 2)

    click.echo(f"Creating Incus storage pool '{pool_name}' backed by Linstor...")

    # Reconcile (idempotent): the pool may already exist from an earlier
    # build at a different replica_count. A bare early-return here would
    # silently ignore a redundancy change in cluster-config, so instead
    # apply the configured place_count to BOTH the Incus pool config and
    # the underlying LINSTOR resource group. This only governs NEW
    # volume placement - LINSTOR never auto-shrinks existing resources,
    # so running VMs are undisturbed.
    rg_name = linstor_cfg.get("resource_group", pool_name)
    ok, stdout, _ = incus_cmd(["storage", "list", "--format", "csv"], timeout=10)
    if ok and pool_name in stdout:
        click.echo(
            f"  Pool '{pool_name}' exists - reconciling place_count={replica_count} "
            f"(Incus pool + LINSTOR RG '{rg_name}')"
        )
        sok, _, serr = incus_cmd(
            ["storage", "set", pool_name, "linstor.resource_group.place_count", str(replica_count)],
            timeout=30,
        )
        if not sok and "already" not in serr.lower():
            click.echo(f"  WARNING: could not set Incus place_count: {serr.strip()[:200]}")
        rok, _, rerr = _linstor_ctl(
            ["resource-group", "modify", rg_name, "--place-count", str(replica_count)],
            timeout=30,
        )
        if rok:
            click.echo(f"  LINSTOR RG '{rg_name}' place-count={replica_count}")
        elif "already" not in rerr.lower():
            click.echo(f"  WARNING: could not modify LINSTOR RG place_count: {rerr.strip()[:200]}")
        return

    # In a cluster, must target each member first
    for node in nodes:
        click.echo(f"  Pending on {node.os_hostname}...")
        ok, _, stderr = incus_cmd(
            [
                "storage",
                "create",
                pool_name,
                "linstor",
                "--target",
                node.os_hostname,
            ],
            timeout=30,
        )
        if not ok and "already" not in stderr.lower():
            click.echo(f"  WARNING: {stderr.strip()[:200]}")

    # Finalize the pool with config
    click.echo(f"  Finalizing pool with {replica_count} replicas on '{storage_pool}'...")
    ok, _, stderr = incus_cmd(
        [
            "storage",
            "create",
            pool_name,
            "linstor",
            f"linstor.resource_group.storage_pool={storage_pool}",
            f"linstor.resource_group.place_count={replica_count}",
        ],
        timeout=60,
    )

    if ok:
        click.echo(f"  Incus storage pool '{pool_name}' created")
    elif "already exists" in stderr:
        click.echo(f"  Pool '{pool_name}' already exists")
    else:
        raise SddcError(stderr.strip())


@linstor.command()
@click.pass_context
def status(ctx):
    """Show Linstor cluster status."""
    click.echo("Linstor Node Status:")
    ok, stdout, stderr = _linstor_ctl(["node", "list"], timeout=15)
    if ok:
        click.echo(stdout)
    else:
        click.echo(f"ERROR: Cannot reach controller: {stderr.strip()}", err=True)
        return

    click.echo("\nStorage Pools:")
    ok, stdout, _ = _linstor_ctl(["storage-pool", "list"], timeout=15)
    if ok:
        click.echo(stdout)

    click.echo("\nResource Groups:")
    ok, stdout, _ = _linstor_ctl(["resource-group", "list"], timeout=15)
    if ok:
        click.echo(stdout)

    click.echo("\nResources:")
    ok, stdout, _ = _linstor_ctl(["resource", "list"], timeout=15)
    if ok:
        click.echo(stdout)


@linstor.command()
@click.pass_context
def verify(ctx):
    """Verify Linstor deployment health."""
    config_dir = _get_config_dir(ctx)
    nodes = load_nodes(config_dir)
    config = load_cluster_config(config_dir)
    linstor_cfg = config.get("linstor", {})
    pool_name = linstor_cfg.get("storage_pool_name", "nvme-pool")
    rg_name = linstor_cfg.get("resource_group", "linstor-pool")
    failures = 0

    click.echo("=== Linstor Verification ===\n")

    # 1. Controller reachable
    click.echo("1. Controller Connectivity:")
    ok, stdout, stderr = _linstor_ctl(["node", "list"], timeout=15)
    click.echo(f"  [{'PASS' if ok else 'FAIL'}] Controller (via linstor-controller container)")
    if not ok:
        failures += 1
        raise SddcError(f"{failures} check(s) failed")

    # 2. All satellite nodes online
    click.echo("\n2. Satellite Nodes:")
    ok, stdout, stderr = _linstor_ctl(["-m", "node", "list"], timeout=15)
    if ok and stdout.strip():
        try:
            data = json.loads(stdout)
            # linstor -m returns [[node1, node2, ...]]
            node_list = data[0] if isinstance(data, list) and data and isinstance(data[0], list) else data
            for n in node_list:
                name = n.get("name", "?")
                conn = n.get("connection_status", "UNKNOWN")
                is_ok = conn == "ONLINE"
                click.echo(f"  [{'PASS' if is_ok else 'FAIL'}] {name}: {conn}")
                if not is_ok:
                    failures += 1
        except json.JSONDecodeError, IndexError, TypeError:
            # Fall back to text output
            for node in nodes:
                in_output = node.os_hostname in stdout
                click.echo(f"  [{'PASS' if in_output else 'FAIL'}] {node.os_hostname}")
                if not in_output:
                    failures += 1

    # 3. Storage pools
    click.echo("\n3. Storage Pools:")
    ok, stdout, _ = _linstor_ctl(["storage-pool", "list"], timeout=15)
    if ok:
        has_pool = pool_name in stdout
        click.echo(f"  [{'PASS' if has_pool else 'FAIL'}] LINSTOR pool '{pool_name}' exists")
        if not has_pool:
            failures += 1

    # 4. Resource group
    click.echo("\n4. Resource Groups:")
    ok, stdout, _ = _linstor_ctl(["resource-group", "list"], timeout=15)
    if ok:
        has_rg = rg_name in stdout
        click.echo(f"  [{'PASS' if has_rg else 'FAIL'}] Resource group '{rg_name}' exists")
        if not has_rg:
            failures += 1

    # 5. Incus linstor pool
    click.echo("\n5. Incus Storage Pool:")
    incus_pool = config.get("incus", {}).get("storage_pool", "linstor-pool")
    ok, stdout, _ = incus_cmd(["storage", "list", "--format", "json"], timeout=10)
    if ok:
        pools = json.loads(stdout) if stdout.strip() else []
        pool = next((p for p in pools if p.get("name") == incus_pool), None)
        has_pool = pool is not None
        pool_status = pool.get("status", "?") if pool else "missing"
        click.echo(f"  [{'PASS' if has_pool else 'FAIL'}] Incus pool '{incus_pool}' ({pool_status})")
        if not has_pool:
            failures += 1
    else:
        click.echo("  [FAIL] Cannot query Incus storage pools")
        failures += 1

    # 6. IncusOS linstor service on all nodes
    click.echo("\n6. IncusOS Satellite Service:")
    for node in nodes:
        r = incus_api(node.os_ip, "/os/1.0/services/linstor")
        if r:
            cfg = r.get("metadata", {}).get("config", {})
            enabled = cfg.get("enabled", False)
            listen = cfg.get("listen_address", "not set")
            click.echo(f"  [{'PASS' if enabled else 'FAIL'}] {node.os_hostname}: enabled={enabled}, listen={listen}")
            if not enabled:
                failures += 1
        else:
            click.echo(f"  [FAIL] {node.os_hostname}: unreachable")
            failures += 1

    click.echo(f"\n{'=' * 40}")
    if failures == 0:
        click.echo("All checks passed")
    else:
        click.echo(f"{failures} check(s) failed")
        raise click.exceptions.Exit(1)


# Diskful-local pinning lives in linstor_pin.py (split to stay under the
# 1000-line limit). The import registers the `pin-local` subcommand on the
# `linstor` group and re-exports the helpers other modules/tests pull from
# `sddc.commands.linstor`. Imported last so `_linstor_ctl`/`time` are already
# defined when linstor_pin resolves them off this module.
from sddc.commands.linstor_pin import (
    _rd_for_incus_volume,
    _resource_node_states,
    _table_cells,
    _wait_uptodate,
    pin_diskful_local,
    pin_local,
)

__all__ = [
    "_rd_for_incus_volume",
    "_resource_node_states",
    "_table_cells",
    "_wait_uptodate",
    "pin_diskful_local",
    "pin_local",
]
