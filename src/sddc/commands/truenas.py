"""TrueNAS management commands: system, pools, datasets, disks, network, apps, shares, users, gpu, immich, inventory."""

import json
import time

import click

from sddc.output import SddcError, get_json_mode, print_table, run_service_command, service_output
from sddc.truenas import TrueNASError, get_immich_client, get_truenas_client


def _get_client(ctx):
    """Get or create TrueNASClient from CLI context."""
    if not hasattr(ctx, "_truenas_client"):
        config_dir = None
        root = ctx
        while root.parent:
            root = root.parent
        if root.obj and hasattr(root.obj, "config_dir"):
            config_dir = root.obj.config_dir
        ctx._truenas_client = get_truenas_client(config_dir)
    return ctx._truenas_client


def _parse_lsblk_pairs(line):
    """Parse a single lsblk -P output line into a dict.

    Example input: 'NAME="sda" SIZE="14.6T" MODEL="ST16000NE000-3UN101" SERIAL="ZVT7BNTS"'
    """
    import re

    result = {}
    for match in re.finditer(r'(\w+)="([^"]*)"', line):
        result[match.group(1).lower()] = match.group(2).strip()
    return result


@click.group()
def truenas():
    """TrueNAS management commands."""
    pass


@truenas.command()
@click.pass_context
def system(ctx):
    """Get system information (CPU, RAM, OS, uptime, kernel)."""

    def _op(client):
        # Kernel and hostname
        ok, uname, _ = client.run("uname -a")
        kernel = uname.strip() if ok else "unknown"

        # OS release
        ok, release, _ = client.run("cat /etc/os-release 2>/dev/null | head -5")
        os_info = {}
        if ok:
            for line in release.strip().split("\n"):
                if "=" in line:
                    k, v = line.split("=", 1)
                    os_info[k] = v.strip('"')

        # CPU
        ok, lscpu, _ = client.run("lscpu 2>/dev/null")
        cpu_info = {}
        if ok:
            for line in lscpu.strip().split("\n"):
                if ":" in line:
                    k, v = line.split(":", 1)
                    cpu_info[k.strip()] = v.strip()

        # Memory
        ok, free_out, _ = client.run("free -h")
        mem_line = ""
        if ok:
            for line in free_out.strip().split("\n"):
                if line.startswith("Mem:"):
                    mem_line = line
                    break

        mem_parts = mem_line.split() if mem_line else []

        # Uptime
        ok, uptime, _ = client.run("uptime -p 2>/dev/null || uptime")
        uptime_str = uptime.strip() if ok else "unknown"

        return {
            "hostname": client.host,
            "kernel": kernel,
            "os_name": os_info.get("NAME", "unknown"),
            "os_version": os_info.get("VERSION", os_info.get("VERSION_ID", "unknown")),
            "cpu_model": cpu_info.get("Model name", "unknown"),
            "cpu_cores": cpu_info.get("CPU(s)", "unknown"),
            "cpu_arch": cpu_info.get("Architecture", "unknown"),
            "memory_total": mem_parts[1] if len(mem_parts) > 1 else "unknown",
            "memory_used": mem_parts[2] if len(mem_parts) > 2 else "unknown",
            "memory_free": mem_parts[3] if len(mem_parts) > 3 else "unknown",
            "uptime": uptime_str,
        }

    run_service_command(ctx, lambda: _get_client(ctx), _op, TrueNASError)


@truenas.command()
@click.pass_context
def pools(ctx):
    """Show ZFS pool health, capacity, and layout."""

    def _op(client):
        pool_list = client.zpool_list()
        # Also get verbose layout
        ok, status_out, _ = client.run("zpool list -v -H")
        return {
            "pools": pool_list,
            "detail": status_out.strip() if ok else "",
        }

    run_service_command(ctx, lambda: _get_client(ctx), _op, TrueNASError)


@truenas.command()
@click.pass_context
def datasets(ctx):
    """Show ZFS datasets with size and compression."""

    def _op(client):
        ds = client.zfs_list()
        return {"datasets": ds}

    run_service_command(ctx, lambda: _get_client(ctx), _op, TrueNASError)


@truenas.command()
@click.pass_context
def disks(ctx):
    """Show physical disk inventory."""

    def _op(client):
        ok, out, _ = client.run("lsblk -d -P -o NAME,SIZE,MODEL,SERIAL,TRAN,ROTA -n")
        if not ok:
            return {"disks": []}
        disks_list = []
        for line in out.strip().split("\n"):
            if not line.strip():
                continue
            disk = _parse_lsblk_pairs(line)
            disk["rotational"] = "HDD" if disk.pop("rota", "0") == "1" else "SSD"
            disks_list.append(disk)
        return {"disks": disks_list}

    run_service_command(ctx, lambda: _get_client(ctx), _op, TrueNASError)


@truenas.command()
@click.pass_context
def network(ctx):
    """Show network interfaces and IPs."""

    def _op(client):
        ok, out, _ = client.run("ip -br addr")
        if not ok:
            return {"interfaces": []}
        ifaces = []
        for line in out.strip().split("\n"):
            if not line.strip():
                continue
            parts = line.split(None, 2)
            ifaces.append(
                {
                    "interface": parts[0] if len(parts) > 0 else "",
                    "state": parts[1] if len(parts) > 1 else "",
                    "addresses": parts[2].strip() if len(parts) > 2 else "",
                }
            )
        return {"interfaces": ifaces}

    run_service_command(ctx, lambda: _get_client(ctx), _op, TrueNASError)


@truenas.command()
@click.pass_context
def apps(ctx):
    """List TrueNAS apps (name, state, version)."""

    def _op(client):
        result = client.midclt("app.query")
        if not isinstance(result, list):
            return {"apps": []}
        apps_list = []
        for app in result:
            apps_list.append(
                {
                    "name": app.get("name", ""),
                    "state": app.get("state", ""),
                    "version": app.get("version", ""),
                    "human_version": app.get("human_version", ""),
                }
            )
        return {"apps": apps_list}

    run_service_command(ctx, lambda: _get_client(ctx), _op, TrueNASError)


@truenas.command()
@click.pass_context
def shares(ctx):
    """Show SMB and NFS shares."""

    def _op(client):
        smb = client.midclt("sharing.smb.query")
        nfs = client.midclt("sharing.nfs.query")

        smb_list = []
        if isinstance(smb, list):
            for s in smb:
                smb_list.append(
                    {
                        "name": s.get("name", ""),
                        "path": s.get("path", ""),
                        "enabled": s.get("enabled", False),
                    }
                )

        nfs_list = []
        if isinstance(nfs, list):
            for n in nfs:
                nfs_list.append(
                    {
                        "path": ", ".join(n.get("paths", [])) if "paths" in n else n.get("path", ""),
                        "enabled": n.get("enabled", False),
                        "networks": ", ".join(n.get("networks", [])),
                    }
                )

        return {"smb_shares": smb_list, "nfs_shares": nfs_list}

    run_service_command(ctx, lambda: _get_client(ctx), _op, TrueNASError)


@truenas.command()
@click.pass_context
def users(ctx):
    """List system users."""

    def _op(client):
        result = client.midclt("user.query")
        if not isinstance(result, list):
            return {"users": []}
        user_list = []
        for u in result:
            user_list.append(
                {
                    "username": u.get("username", ""),
                    "uid": u.get("uid", ""),
                    "full_name": u.get("full_name", ""),
                    "shell": u.get("shell", ""),
                    "builtin": u.get("builtin", False),
                }
            )
        return {"users": user_list}

    run_service_command(ctx, lambda: _get_client(ctx), _op, TrueNASError)


@truenas.command()
@click.pass_context
def gpu(ctx):
    """Show GPU devices and ROCm status."""

    def _op(client):
        # PCI GPU devices
        ok, lspci, _ = client.run("lspci 2>/dev/null | grep -iE 'vga|3d|display'")
        gpu_devices = lspci.strip().split("\n") if ok and lspci.strip() else []

        # /dev/kfd
        ok, kfd, _ = client.run("ls -la /dev/kfd 2>/dev/null")
        kfd_present = ok and "/dev/kfd" in kfd

        # /dev/dri
        ok, dri, _ = client.run("ls -la /dev/dri/ 2>/dev/null")
        dri_devices = dri.strip() if ok else ""

        # ROCm info
        ok, rocm, _ = client.run("rocm-smi --showid --showproductname 2>/dev/null | head -20")
        rocm_info = rocm.strip() if ok and rocm.strip() else "rocm-smi not available"

        return {
            "gpu_devices": gpu_devices,
            "kfd_present": kfd_present,
            "dri_devices": dri_devices,
            "rocm_info": rocm_info,
        }

    run_service_command(ctx, lambda: _get_client(ctx), _op, TrueNASError)


@truenas.command(name="inventory")
@click.pass_context
def full_inventory(ctx):
    """Full system inventory (all subcommands combined)."""
    jm = get_json_mode(ctx)
    try:
        client = _get_client(ctx)
        data = {}

        # System info
        ok, uname, _ = client.run("uname -a")
        data["kernel"] = uname.strip() if ok else "unknown"

        ok, release, _ = client.run("cat /etc/os-release 2>/dev/null | head -5")
        os_info = {}
        if ok:
            for line in release.strip().split("\n"):
                if "=" in line:
                    k, v = line.split("=", 1)
                    os_info[k] = v.strip('"')
        data["os_name"] = os_info.get("NAME", "unknown")
        data["os_version"] = os_info.get("VERSION", os_info.get("VERSION_ID", "unknown"))

        ok, lscpu, _ = client.run("lscpu 2>/dev/null")
        cpu_info = {}
        if ok:
            for line in lscpu.strip().split("\n"):
                if ":" in line:
                    k, v = line.split(":", 1)
                    cpu_info[k.strip()] = v.strip()
        data["cpu_model"] = cpu_info.get("Model name", "unknown")
        data["cpu_cores"] = cpu_info.get("CPU(s)", "unknown")

        ok, free_out, _ = client.run("free -h")
        if ok:
            for line in free_out.strip().split("\n"):
                if line.startswith("Mem:"):
                    parts = line.split()
                    data["memory_total"] = parts[1] if len(parts) > 1 else "unknown"
                    data["memory_used"] = parts[2] if len(parts) > 2 else "unknown"
                    break

        ok, uptime, _ = client.run("uptime -p 2>/dev/null || uptime")
        data["uptime"] = uptime.strip() if ok else "unknown"

        # Pools
        data["pools"] = client.zpool_list()

        # Datasets
        data["datasets"] = client.zfs_list()

        # Disks
        ok, out, _ = client.run("lsblk -d -P -o NAME,SIZE,MODEL,SERIAL,TRAN,ROTA -n")
        disks_list = []
        if ok:
            for line in out.strip().split("\n"):
                if not line.strip():
                    continue
                disk = _parse_lsblk_pairs(line)
                disk["rotational"] = "HDD" if disk.pop("rota", "0") == "1" else "SSD"
                disks_list.append(disk)
        data["disks"] = disks_list

        # Network
        ok, out, _ = client.run("ip -br addr")
        ifaces = []
        if ok:
            for line in out.strip().split("\n"):
                if not line.strip():
                    continue
                parts = line.split(None, 2)
                ifaces.append(
                    {
                        "interface": parts[0] if len(parts) > 0 else "",
                        "state": parts[1] if len(parts) > 1 else "",
                        "addresses": parts[2].strip() if len(parts) > 2 else "",
                    }
                )
        data["interfaces"] = ifaces

        # Apps
        try:
            result = client.midclt("app.query")
            if isinstance(result, list):
                data["apps"] = [
                    {
                        "name": a.get("name", ""),
                        "state": a.get("state", ""),
                        "version": a.get("version", ""),
                    }
                    for a in result
                ]
            else:
                data["apps"] = []
        except TrueNASError:
            data["apps"] = []

        # Shares
        try:
            smb = client.midclt("sharing.smb.query")
            data["smb_shares"] = [
                {"name": s.get("name", ""), "path": s.get("path", "")} for s in (smb if isinstance(smb, list) else [])
            ]
        except TrueNASError:
            data["smb_shares"] = []

        try:
            nfs = client.midclt("sharing.nfs.query")
            data["nfs_shares"] = [
                {
                    "path": ", ".join(n.get("paths", [])) if "paths" in n else n.get("path", ""),
                }
                for n in (nfs if isinstance(nfs, list) else [])
            ]
        except TrueNASError:
            data["nfs_shares"] = []

        # Users
        try:
            result = client.midclt("user.query")
            if isinstance(result, list):
                data["users"] = [{"username": u.get("username", ""), "uid": u.get("uid", "")} for u in result]
            else:
                data["users"] = []
        except TrueNASError:
            data["users"] = []

        # GPU
        ok, lspci, _ = client.run("lspci 2>/dev/null | grep -iE 'vga|3d|display'")
        data["gpu_devices"] = lspci.strip().split("\n") if ok and lspci.strip() else []

        ok, kfd, _ = client.run("ls -la /dev/kfd 2>/dev/null")
        data["kfd_present"] = ok and "/dev/kfd" in kfd

        ok, dri, _ = client.run("ls -la /dev/dri/ 2>/dev/null")
        data["dri_devices"] = dri.strip() if ok else ""

        service_output(data, jm)

    except TrueNASError as e:
        raise SddcError(str(e), json_mode=jm) from e


# ──────────────────────────────────────────────────────────────────────────
# Generic app log viewer
# ──────────────────────────────────────────────────────────────────────────


@truenas.command(name="logs")
@click.argument("app_name")
@click.argument("container", default="")
@click.option("-n", "--lines", default=50, help="Number of log lines to show")
@click.pass_context
def app_logs(ctx, app_name, container, lines):
    """Show Docker logs for any TrueNAS app container.

    Examples:
      sddc truenas logs rclone-dropbox
      sddc truenas logs icloud-pipeline icloudpd
      sddc truenas logs immich server -n 200
    """
    jm = get_json_mode(ctx)
    try:
        client = _get_client(ctx)
        all_containers = _immich_containers(client, app_name)
        if not all_containers:
            raise SddcError(f"No containers found for app '{app_name}'.")

        if container:
            match = _find_container(all_containers, container)
            if not match:
                svcs = [c.get("service_name", "?") for c in all_containers]
                raise SddcError(f"No container matching '{container}'. Available: {', '.join(svcs)}")
        elif len(all_containers) == 1:
            match = all_containers[0]
        else:
            svcs = [c.get("service_name", "?") for c in all_containers]
            raise SddcError(f"Multiple containers in '{app_name}'. Specify one: {', '.join(svcs)}")

        cid = match.get("id", "")
        parsed = client.container_log_lines(cid, lines)
        log_text = "\n".join(parsed) if parsed else "(no log output)"

        if jm:
            click.echo(json.dumps({"app": app_name, "container": cid, "lines": lines, "logs": log_text}, indent=2))
        else:
            svc = match.get("service_name", cid[:12])
            click.echo(f"--- {app_name}/{svc} (last {lines} lines) ---")
            click.echo(log_text)

    except TrueNASError as e:
        raise SddcError(str(e)) from e


# ──────────────────────────────────────────────────────────────────────────
# Immich app management
# ──────────────────────────────────────────────────────────────────────────


def _get_immich(ctx):
    """Get or create ImmichClient from CLI context."""
    if not hasattr(ctx, "_immich_client"):
        config_dir = None
        root = ctx
        while root.parent:
            root = root.parent
        if root.obj and hasattr(root.obj, "config_dir"):
            config_dir = root.obj.config_dir
        ctx._immich_client = get_immich_client(config_dir)
    return ctx._immich_client


def _immich_containers(client, app_name="immich"):
    """Get Immich container info. Returns flat list of container dicts."""
    raw = client.midclt("app.container_ids", app_name)
    if isinstance(raw, str):
        ids = [x.strip() for x in raw.split("\n") if x.strip()]
        return [{"id": cid, "service_name": cid} for cid in ids]
    if isinstance(raw, dict):
        result = []
        for key, val in raw.items():
            if isinstance(val, dict):
                result.append(val)
            else:
                result.append({"id": key, "service_name": str(val)})
        return result
    if isinstance(raw, list):
        return raw
    return []


def _find_container(containers, pattern):
    """Find a container whose id or service_name matches a pattern."""
    pattern_lower = pattern.lower()
    for c in containers:
        cid = c.get("id", "")
        svc = c.get("service_name", "")
        if pattern_lower in cid.lower() or pattern_lower in svc.lower():
            return c
    return None


@truenas.group()
def immich():
    """Immich app management (containers, logs, jobs, status, config, zfs)."""
    pass


@immich.command()
@click.pass_context
def containers(ctx):
    """List all Immich containers and their status."""

    def _op(client):
        return {"containers": _immich_containers(client)}

    run_service_command(ctx, lambda: _get_client(ctx), _op, TrueNASError)


@immich.command()
@click.argument("container", default="machine-learning")
@click.option("-n", "--lines", default=50, help="Number of log lines to show")
@click.pass_context
def logs(ctx, container, lines):
    """Show logs for an Immich container.

    CONTAINER can be 'machine-learning', 'server', 'postgres', 'valkey'.
    """
    jm = get_json_mode(ctx)
    try:
        client = _get_client(ctx)
        all_containers = _immich_containers(client)
        if not all_containers:
            raise SddcError("No Immich containers found.")

        match = _find_container(all_containers, container)
        if not match:
            svcs = [c.get("service_name", "?") for c in all_containers]
            raise SddcError(f"No container matching '{container}'. Available: {', '.join(svcs)}")

        cid = match.get("id", "")
        parsed = client.container_log_lines(cid, lines)
        log_text = "\n".join(parsed) if parsed else "(no log output)"

        if jm:
            click.echo(json.dumps({"container": cid, "lines": lines, "logs": log_text}, indent=2))
        else:
            svc = match.get("service_name", cid[:12])
            click.echo(f"--- {svc} (last {lines} lines) ---")
            click.echo(log_text)

    except TrueNASError as e:
        raise SddcError(str(e)) from e


@immich.command()
@click.pass_context
def status(ctx):
    """Show Immich app status: version, containers, jobs, config."""
    jm = get_json_mode(ctx)
    try:
        client = _get_client(ctx)
        data = {}

        # App state via midclt
        try:
            app_list = client.midclt("app.query")
            if isinstance(app_list, list):
                for app in app_list:
                    if app.get("name") == "immich":
                        data["app_state"] = app.get("state", "unknown")
                        data["app_version"] = app.get("human_version", app.get("version", "unknown"))
                        break
        except TrueNASError:
            data["app_state"] = "error querying"

        # Containers
        try:
            all_containers = _immich_containers(client)
            data["containers"] = [
                {
                    "service": c.get("service_name", "?"),
                    "state": c.get("state", "?"),
                    "image": c.get("image", "?").split("/")[-1],
                }
                for c in all_containers
            ]
        except TrueNASError:
            data["containers"] = []

        # GPU
        ok, rocm, _ = client.run("rocm-smi --showuse 2>/dev/null | head -15")
        data["gpu_utilization"] = rocm.strip() if ok and rocm.strip() else "rocm-smi not available"

        # Immich API info
        try:
            ic = _get_immich(ctx)
            data["api_version"] = ic.server_version()

            # Key config values
            cfg = ic.system_config()
            ml = cfg.get("machineLearning", {})
            ff = cfg.get("ffmpeg", {})
            data["config"] = {
                "ml_urls": ml.get("urls", []),
                "clip_model": ml.get("clip", {}).get("modelName", "?"),
                "ffmpeg_preset": ff.get("preset", "?"),
                "ffmpeg_accel": ff.get("accel", "?"),
                "public_users": cfg.get("server", {}).get("publicUsers"),
            }

            # Jobs summary
            jobs_data = ic.jobs()
            job_rows = []
            for name, info in sorted(jobs_data.items()):
                jc = info.get("jobCounts", {})
                qs = info.get("queueStatus", {})
                a, w = jc.get("active", 0), jc.get("waiting", 0)
                f = jc.get("failed", 0)
                paused = qs.get("isPaused", False)
                if a or w or f or paused:
                    job_rows.append(
                        {
                            "job": name,
                            "active": a,
                            "waiting": w,
                            "failed": f,
                            "status": "PAUSED" if paused else "running",
                        }
                    )
            data["jobs"] = job_rows if job_rows else [{"job": "(all idle)"}]

            # Stats
            stats = ic.server_stats()
            data["assets"] = {
                "photos": stats.get("photos", 0),
                "videos": stats.get("videos", 0),
                "usage_gb": round(stats.get("usage", 0) / (1024**3), 1),
            }
        except TrueNASError:
            data["api"] = "not configured (set immich_url/immich_api_key in truenas.json)"
        except Exception as e:
            data["api_error"] = str(e)

        service_output(data, jm)

    except TrueNASError as e:
        raise SddcError(str(e), json_mode=jm) from e


@immich.command()
@click.option("--watch", "-w", default=0, help="Re-check every N seconds (0=once)")
@click.pass_context
def jobs(ctx, watch):
    """Show Immich job queue status.

    Use --watch 30 to monitor progress with throughput estimates.
    """
    jm = get_json_mode(ctx)
    try:
        ic = _get_immich(ctx)

        prev_snap = None
        while True:
            jobs_data = ic.jobs()

            if jm:
                click.echo(json.dumps(jobs_data, indent=2))
                return

            if prev_snap and watch:
                click.echo(f"\nImmich Jobs (delta over {watch}s):")
                click.echo(f"  {'Job':40s} {'rate/s':>8} {'active':>7} {'waiting':>10} {'failed':>7} {'status':>8}")
                click.echo(f"  {'-' * 40} {'-' * 8} {'-' * 7} {'-' * 10} {'-' * 7} {'-' * 8}")
            else:
                click.echo("Immich Jobs:")
                click.echo(f"  {'Job':40s} {'active':>7} {'waiting':>10} {'failed':>7} {'status':>8}")
                click.echo(f"  {'-' * 40} {'-' * 7} {'-' * 10} {'-' * 7} {'-' * 8}")

            for name in sorted(jobs_data.keys()):
                info = jobs_data[name]
                jc = info.get("jobCounts", {})
                qs = info.get("queueStatus", {})
                a = jc.get("active", 0)
                w = jc.get("waiting", 0)
                f = jc.get("failed", 0)
                paused = qs.get("isPaused", False)
                st = "PAUSED" if paused else ("ACTIVE" if a or w else "idle")

                if not (a or w or f or paused):
                    continue

                if prev_snap and watch:
                    pw = prev_snap.get(name, {}).get("jobCounts", {}).get("waiting", 0)
                    processed = pw - w
                    rate = processed / watch if processed > 0 else 0
                    click.echo(f"  {name:40s} {rate:>7.1f} {a:>7} {w:>10,} {f:>7} {st:>8}")
                else:
                    click.echo(f"  {name:40s} {a:>7} {w:>10,} {f:>7} {st:>8}")

            if not watch:
                return

            prev_snap = jobs_data
            time.sleep(watch)

    except TrueNASError as e:
        raise SddcError(str(e), json_mode=jm) from e
    except KeyboardInterrupt:
        pass


@immich.command(name="config")
@click.pass_context
def immich_config(ctx):
    """Show Immich system configuration (ML, FFmpeg, server)."""
    jm = get_json_mode(ctx)
    try:
        ic = _get_immich(ctx)
        cfg = ic.system_config()

        if jm:
            click.echo(json.dumps(cfg, indent=2))
            return

        ml = cfg.get("machineLearning", {})
        ff = cfg.get("ffmpeg", {})
        srv = cfg.get("server", {})
        st = cfg.get("storageTemplate", {})

        click.echo("Machine Learning:")
        click.echo(f"  enabled:          {ml.get('enabled')}")
        click.echo(f"  urls:             {ml.get('urls')}")
        click.echo(f"  clip.modelName:   {ml.get('clip', {}).get('modelName')}")
        click.echo(f"  clip.enabled:     {ml.get('clip', {}).get('enabled')}")
        click.echo(f"  face.modelName:   {ml.get('facialRecognition', {}).get('modelName')}")
        click.echo(f"  face.enabled:     {ml.get('facialRecognition', {}).get('enabled')}")

        click.echo("\nFFmpeg:")
        click.echo(f"  preset:           {ff.get('preset')}")
        click.echo(f"  transcode:        {ff.get('transcode')}")
        click.echo(f"  accel:            {ff.get('accel')}")
        click.echo(f"  accelDecode:      {ff.get('accelDecode')}")
        click.echo(f"  targetVideoCodec: {ff.get('targetVideoCodec')}")

        click.echo("\nServer:")
        click.echo(f"  publicUsers:      {srv.get('publicUsers')}")
        click.echo(f"  externalDomain:   {srv.get('externalDomain')}")

        click.echo("\nStorage Template:")
        click.echo(f"  enabled:          {st.get('enabled')}")
        click.echo(f"  template:         {st.get('template')}")

    except TrueNASError as e:
        raise SddcError(str(e), json_mode=jm) from e


@immich.command(name="config-set")
@click.option("--ml-url", help="Set ML URL (e.g. http://machine-learning:32002)")
@click.option("--clip-model", help="Set CLIP model name")
@click.option("--ffmpeg-preset", help="Set FFmpeg preset (ultrafast/quality/etc)")
@click.option("--ffmpeg-accel", help="Set FFmpeg acceleration (vaapi/disabled/etc)")
@click.option("--public-users/--no-public-users", default=None, help="Enable/disable public registration")
@click.pass_context
def config_set(ctx, ml_url, clip_model, ffmpeg_preset, ffmpeg_accel, public_users):
    """Modify Immich system configuration."""
    jm = get_json_mode(ctx)
    try:
        ic = _get_immich(ctx)
        cfg = ic.system_config()
        changes = []

        if ml_url is not None:
            old = cfg["machineLearning"]["urls"]
            cfg["machineLearning"]["urls"] = [ml_url]
            changes.append(f"ml.urls: {old} -> [{ml_url}]")

        if clip_model is not None:
            old = cfg["machineLearning"]["clip"]["modelName"]
            cfg["machineLearning"]["clip"]["modelName"] = clip_model
            changes.append(f"clip.model: {old} -> {clip_model}")

        if ffmpeg_preset is not None:
            old = cfg["ffmpeg"]["preset"]
            cfg["ffmpeg"]["preset"] = ffmpeg_preset
            changes.append(f"ffmpeg.preset: {old} -> {ffmpeg_preset}")

        if ffmpeg_accel is not None:
            old = cfg["ffmpeg"]["accel"]
            cfg["ffmpeg"]["accel"] = ffmpeg_accel
            changes.append(f"ffmpeg.accel: {old} -> {ffmpeg_accel}")

        if public_users is not None:
            old = cfg["server"]["publicUsers"]
            cfg["server"]["publicUsers"] = public_users
            changes.append(f"publicUsers: {old} -> {public_users}")

        if not changes:
            raise SddcError("No changes specified. Use --help to see options.")

        ic.set_system_config(cfg)

        if jm:
            click.echo(json.dumps({"changes": changes}, indent=2))
        else:
            click.echo("Applied:")
            for c in changes:
                click.echo(f"  {c}")

    except TrueNASError as e:
        raise SddcError(str(e), json_mode=jm) from e


@immich.command(name="job-start")
@click.argument("job_names", nargs=-1, required=True)
@click.option("--force", "-f", is_flag=True, help="Queue all items (not just pending)")
@click.pass_context
def job_start(ctx, job_names, force):
    """Start or resume Immich jobs.

    Examples: sddc truenas immich job-start thumbnailGeneration smartSearch
    """
    jm = get_json_mode(ctx)
    try:
        ic = _get_immich(ctx)
        results = []
        for name in job_names:
            r = ic.job_command(name, "start", force=force)
            jc = r.get("jobCounts", {})
            results.append(
                {
                    "job": name,
                    "active": jc.get("active", 0),
                    "waiting": jc.get("waiting", 0),
                }
            )
        if jm:
            click.echo(json.dumps(results, indent=2))
        else:
            for r in results:
                click.echo(f"  {r['job']}: started (active={r['active']}, waiting={r['waiting']:,})")

    except TrueNASError as e:
        raise SddcError(str(e)) from e


@immich.command(name="job-pause")
@click.argument("job_names", nargs=-1, required=True)
@click.pass_context
def job_pause(ctx, job_names):
    """Pause Immich jobs.

    Examples: sddc truenas immich job-pause smartSearch faceDetection
    """
    jm = get_json_mode(ctx)
    try:
        ic = _get_immich(ctx)
        for name in job_names:
            r = ic.job_command(name, "pause")
            paused = r.get("queueStatus", {}).get("isPaused", "?")
            if jm:
                click.echo(json.dumps({"job": name, "paused": paused}))
            else:
                click.echo(f"  {name}: paused={paused}")

    except TrueNASError as e:
        raise SddcError(str(e)) from e


@immich.command(name="zfs")
@click.pass_context
def immich_zfs(ctx):
    """Show ZFS datasets for Immich with tuning info."""
    jm = get_json_mode(ctx)
    try:
        client = _get_client(ctx)
        props = "name,used,avail,recordsize,compression,atime"
        datasets = []
        for pool in ["hdd/immich-production", "nvme/immich-production"]:
            try:
                ds = client.zfs_list(dataset=pool, props=props)
                datasets.extend(ds)
            except TrueNASError:
                pass

        if jm:
            click.echo(json.dumps({"datasets": datasets}, indent=2))
        else:
            click.echo("Immich ZFS Datasets:")
            print_table(datasets)

        # Also show storage mounts from app config
        try:
            app_cfg = client.midclt("app.config", "immich")
            additional = app_cfg.get("storage", {}).get("additional_storage", [])
            if additional:
                if not jm:
                    click.echo("\nApp Storage Mounts:")
                    for m in additional:
                        path = m.get("host_path_config", {}).get("path", "?")
                        mp = m.get("mount_path", "?")
                        tier = "[HDD]" if "hdd" in path else "[NVMe]"
                        click.echo(f"  {path} -> {mp}  {tier}")
        except TrueNASError:
            pass

    except TrueNASError as e:
        raise SddcError(str(e), json_mode=jm) from e


@immich.command(name="zfs-tune")
@click.option("--dry-run", is_flag=True, help="Show what would change without applying")
@click.pass_context
def zfs_tune(ctx, dry_run):
    """Apply recommended ZFS tuning for Immich datasets."""
    jm = get_json_mode(ctx)
    try:
        client = _get_client(ctx)
        tuning = {
            "hdd/immich-production/data": {"recordsize": "1M"},
            "hdd/immich-production/encoded-video": {"recordsize": "1M", "compression": "OFF"},
            "hdd/immich-production/pgbackup": {"compression": "lz4"},
            "nvme/immich-production/pgdata": {"recordsize": "16K"},
            "nvme/immich-production/thumbs": {"recordsize": "128K"},
            "nvme/immich-production/ml-cache": {"recordsize": "1M", "compression": "OFF"},
            "nvme/immich-production/profile": {"compression": "lz4"},
        }

        results = []
        for dataset, props in tuning.items():
            if dry_run:
                results.append({"dataset": dataset, "changes": props, "status": "dry-run"})
                continue
            try:
                client.pool_dataset_update(dataset, props)
                results.append({"dataset": dataset, "changes": props, "status": "OK"})
            except TrueNASError as e:
                results.append({"dataset": dataset, "changes": props, "status": f"FAIL: {e}"})

        if jm:
            click.echo(json.dumps(results, indent=2))
        else:
            prefix = "[DRY RUN] " if dry_run else ""
            for r in results:
                props_str = ", ".join(f"{k}={v}" for k, v in r["changes"].items())
                click.echo(f"  {prefix}{r['dataset']:50s} {props_str:30s} [{r['status']}]")

    except TrueNASError as e:
        raise SddcError(str(e), json_mode=jm) from e
