"""incusos provider-state commands: set-provider, reconcile-provider, update."""

import time

import click

from sddc.config import ConfigError
from sddc.context import pass_context
from sddc.output import SddcError, print_multi_node_results
from sddc.tools.incus import incus_api, incus_cmd

from ._core import (
    INCUSOS_API_PORT_UPDATE,
    _check_debug_log_for_problems,
    _ensure_remote,
    _put_provider_config,
    _put_update_config,
    _read_provider_config,
    _read_update_config,
    _temp_provider,
)
from ._group import incusos


@incusos.command(name="set-provider")
@click.argument("provider_name", type=click.Choice(["images", "local", "operations-center"]))
@click.option(
    "--check-frequency",
    "check_frequency",
    default=None,
    help='Set the update check_frequency (Go duration string, or "never").',
)
@pass_context
def set_provider(nctx, provider_name, check_frequency):
    """Set the IncusOS update provider on node(s).

    \b
    Providers:
      - images:           default upstream CDN (images.linuxcontainers.org)
      - local:            reads updates from /root/updates/ on the node
                          (developer-oriented; current sddc-cli airgap path)
      - operations-center: managed by FuturFusion Operations Center
                          (NOT YET SUPPORTED - Phase 1 reserves the name)

    \b
    Use --check-frequency to also set the update poll interval. The
    special value "never" disables automatic update checks entirely
    (recommended together with --provider local).
    """
    if provider_name == "operations-center":
        raise SddcError(
            "Operations Center provider not yet supported in sddc-cli. "
            "OC bootstrap, TLS/CA trust, and token storage are tracked separately. "
            "Use --provider local with --check-frequency never for the current airgap path.",
            json_mode=nctx.json_mode,
        )

    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    results = []
    for node in nctx.nodes:
        ip = node.os_ip
        if not ip:
            results.append({"node": node.hostname, "success": False, "error": "No os_ip configured"})
            continue

        try:
            from sddc import provider_journal as pj

            # Refuse to clobber a pending journal - operator should run
            # reconcile-provider first.
            existing = pj.read_entry(node.hostname)
            if existing is not None:
                raise Exception(
                    f"Pending provider operation journal exists for {node.hostname} "
                    f"(operation_id={existing.operation_id}, started "
                    f"{int(time.time() - existing.created_at)}s ago by pid={existing.pid} "
                    f"on {existing.hostname}). Run 'sddc incusos reconcile-provider' first."
                )

            with pj.acquire_provider_lock(node.hostname):
                prev_provider_config = _read_provider_config(ip)
                prev_provider_name = prev_provider_config.get("name", "")

                if prev_provider_name != provider_name:
                    pj.write_entry(
                        node.hostname,
                        target=provider_name,
                        prev_config=prev_provider_config,
                        observed_config=prev_provider_config,
                    )
                    try:
                        _put_provider_config(ip, {"name": provider_name})
                    finally:
                        pj.clear_entry(node.hostname)

                if check_frequency is not None:
                    upd_config = _read_update_config(ip)
                    upd_config["check_frequency"] = check_frequency
                    _put_update_config(ip, upd_config)

            verified_provider = _read_provider_config(ip).get("name", "?")
            verified_freq = _read_update_config(ip).get("check_frequency", "?") if check_frequency else None

            data = {
                "provider": verified_provider,
                "previous_provider": prev_provider_name or "(none)",
            }
            if verified_freq is not None:
                data["check_frequency"] = verified_freq
            results.append({"node": node.hostname, "success": True, "data": data})
        except Exception as e:
            results.append({"node": node.hostname, "success": False, "error": str(e)})

    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)


@incusos.command(name="reconcile-provider")
@click.option(
    "--recover-stale",
    is_flag=True,
    help="Take over an orphan journal whose holder pid is dead and whose hostname matches.",
)
@pass_context
def reconcile_provider(nctx, recover_stale):
    """Reconcile any pending provider-flip journals.

    \b
    For each on-disk journal (file name = IncusOS node hostname):
      1. Acquire the per-node lock (with --recover-stale if requested).
      2. If the node is already on the journal's `prev_config`, clear
         the journal (a prior run died after restoring).
      3. Otherwise, restore the redacted prev_config and clear the
         journal. Print a warning for any redacted secret fields the
         operator may need to re-inject (relevant once OC tokens land;
         today's local/images configs have no secrets).
    """
    from sddc import provider_journal as pj
    from sddc.config import load_nodes

    journal_dir = pj.JOURNAL_DIR_DEFAULT
    if not journal_dir.exists():
        click.echo("No pending provider journals.")
        return

    journal_files = sorted(p for p in journal_dir.iterdir() if p.suffix == ".json")
    if not journal_files:
        click.echo("No pending provider journals.")
        return

    # Build node-by-hostname index from the *full* cluster inventory,
    # not from --node selectors: a journal might exist for any node,
    # and reconcile is a global recovery action.
    try:
        all_nodes = load_nodes(nctx.config_dir)
    except ConfigError as e:
        raise SddcError(f"Cannot load cluster config: {e}", json_mode=nctx.json_mode) from e
    nodes_by_name = {n.hostname: n for n in all_nodes}

    results = []
    for jpath in journal_files:
        node_key = jpath.stem
        node = nodes_by_name.get(node_key)
        if node is None or not node.os_ip:
            results.append(
                {
                    "node": node_key,
                    "success": False,
                    "error": "Node not found in cluster config or no os_ip",
                }
            )
            continue
        try:
            with pj.acquire_provider_lock(node_key, recover_stale=recover_stale):
                entry = pj.read_entry(node_key)
                if entry is None:
                    pj.clear_entry(node_key)
                    results.append({"node": node_key, "success": True, "data": {"action": "cleared-stale-empty"}})
                    continue

                current = _read_provider_config(node.os_ip)
                if current == entry.prev_config_redacted:
                    pj.clear_entry(node_key)
                    results.append({"node": node_key, "success": True, "data": {"action": "cleared-already-restored"}})
                    continue

                redacted_secret_fields = [k for k in pj.SECRET_FIELDS if k in str(entry.prev_config_redacted)]
                _put_provider_config(node.os_ip, entry.prev_config_redacted)
                pj.clear_entry(node_key)
                data = {
                    "action": "restored",
                    "target_was": entry.target,
                    "restored_provider": entry.prev_config_redacted.get("name", "?"),
                }
                if redacted_secret_fields:
                    data["warning"] = (
                        f"Restored config contains redacted secret fields ({redacted_secret_fields}); "
                        "re-inject them via 'sddc incusos set-provider' if needed."
                    )
                results.append({"node": node_key, "success": True, "data": data})
        except pj.ProviderLockBusy as e:
            results.append({"node": node_key, "success": False, "error": str(e)})
        except Exception as e:
            results.append({"node": node_key, "success": False, "error": str(e)})

    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)


@incusos.command(name="update")
@click.option("--timeout", "update_timeout", default=600, type=int, help="Max wait for update download (seconds).")
@click.option("--api-timeout", "api_timeout", default=300, type=int, help="Max wait for API after reboot (seconds).")
@click.option(
    "--require-clean/--no-require-clean",
    default=True,
    help="Abort before any provider flip if the node is on the backup image (issue #1065). Default: on.",
)
@click.option(
    "--force-resume",
    is_flag=True,
    help="Run reconcile-provider before update if a journal exists for this node (instead of refusing).",
)
@pass_context
def update(nctx, update_timeout, api_timeout, require_clean, force_resume):
    """Update IncusOS on node(s) to the latest available version.

    \b
    For each node (serially):
      1. Check current and available versions
      2. Pre-flight: detect problematic/backup state
         (see --require-clean; covers issue #1065)
      3. Skip if already up to date
      4. Ensure Incus remote exists
      5. Trigger update check via CLI (provider flipped to "images"
         under a journal-protected context manager - recoverable on
         crash via 'sddc incusos reconcile-provider')
      6. Poll for staging (needs_reboot=true)
      7. Reboot via CLI (graceful, required for A/B partition swap)
      8. Wait for API and verify version changed
      9. Post-update health check (detect rollback)
    """
    from sddc import provider_journal as pj

    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    results = []
    for node in nctx.nodes:
        hostname = node.os_hostname or node.hostname
        ip = node.os_ip

        if not ip:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": "No os_ip configured",
                }
            )
            continue

        click.echo(f"\n{'=' * 60}")
        click.echo(f"[{hostname}] Checking for IncusOS update")
        click.echo(f"{'=' * 60}")

        try:
            # Refuse to clobber an existing journal unless --force-resume.
            existing = pj.read_entry(node.hostname)
            if existing is not None:
                if not force_resume:
                    raise Exception(
                        f"Pending provider journal exists (operation_id={existing.operation_id}, "
                        f"target={existing.target}). Run 'sddc incusos reconcile-provider' "
                        "or pass --force-resume."
                    )
                click.echo(f"[{hostname}] --force-resume set: reconciling pending journal first")
                # Best-effort: read prior config from the journal, restore it, clear marker.
                try:
                    _put_provider_config(ip, existing.prev_config_redacted)
                except Exception as exc:
                    click.echo(f"[{hostname}]   Reconcile attempt failed: {exc}")
                pj.clear_entry(node.hostname)

            # Step 1: Check current version
            os_info = incus_api(ip, "/os/1.0")
            if os_info is None:
                raise Exception(f"Cannot reach IncusOS API at {ip}:{INCUSOS_API_PORT_UPDATE}")

            os_env = os_info.get("metadata", {}).get("environment", {})
            current_version = os_env.get("os_version", "")
            available_version = os_env.get("os_version_next", "")

            click.echo(f"[{hostname}] Current: {current_version}")
            click.echo(f"[{hostname}] Available: {available_version or '(unknown)'}")

            # Step 2: Pre-flight -- detect problematic/backup state
            remote_name = hostname
            _ensure_remote(remote_name, ip)

            problematic, backup_boot, log_details = _check_debug_log_for_problems(remote_name)
            if backup_boot and require_clean:
                # Issue #1065: continually re-attempting updates while the
                # node sits on the backup image just spins on the rollback.
                # Hard-stop before any provider flip happens.
                raise Exception(
                    f"Node booted from BACKUP image -- update aborted under --require-clean. "
                    f"A previous update was rolled back; reinstall recommended: "
                    f"sddc --node {node.hostname} incusos provision. Log: {log_details}"
                )
            if backup_boot:
                click.echo(f"[{hostname}] WARNING: Node booted from BACKUP image (--no-require-clean: continuing)")
            if problematic:
                raise Exception(
                    f"Update version marked as PROBLEMATIC by IncusOS. "
                    f"A previous update was rolled back. Node needs reinstall "
                    f"to clear this state. Log: {log_details}"
                )

            # Step 3: Skip if already up to date
            if current_version and available_version and current_version == available_version:
                click.echo(f"[{hostname}] Already up to date")
                results.append(
                    {
                        "node": node.hostname,
                        "success": True,
                        "data": {
                            "message": "Already up to date",
                            "version": current_version,
                            "skipped": True,
                        },
                    }
                )
                continue

            original_version = current_version

            # Step 4: Snapshot the update config (the provider config is
            # owned by the _temp_provider context manager below).
            saved_update_config = _read_update_config(ip)

            # Step 5+6: Flip provider to "images" for the duration of the
            # update download/staging cycle. _temp_provider owns the
            # journal: a crash anywhere in this block leaves a recoverable
            # marker that 'sddc incusos reconcile-provider' can replay.
            current_provider_name = _read_provider_config(ip).get("name", "images")
            target_for_download = "images" if current_provider_name == "local" else current_provider_name

            new_version = None
            with _temp_provider(node.hostname, ip, target_for_download):
                # Step 5: Trigger update check
                try:
                    click.echo(f"[{hostname}] Triggering update check via CLI...")
                    ok, stdout, stderr = incus_cmd(
                        ["admin", "os", "system", "update", "check", f"{remote_name}:"],
                        timeout=60,
                    )
                    if ok:
                        click.echo(f"[{hostname}]   Update check triggered")
                    else:
                        click.echo(f"[{hostname}]   CLI trigger failed: {stderr.strip()}")
                        click.echo(f"[{hostname}]   Trying config-based fallback...")
                        _put_update_config(
                            ip,
                            {
                                "check_frequency": "30s",
                                "channel": saved_update_config.get("channel", "stable"),
                                "auto_reboot": False,
                            },
                        )
                        click.echo(f"[{hostname}]   Set check_frequency=30s, waiting...")
                        time.sleep(90)
                finally:
                    # Always restore the update config; provider restore is
                    # handled by _temp_provider on its own exit.
                    _put_update_config(ip, saved_update_config)
                    click.echo(f"[{hostname}]   Update config restored")

                # Step 6: Poll for staging (needs_reboot=true)
                click.echo(f"[{hostname}] Waiting for update to stage (timeout: {update_timeout}s)...")
                deadline = time.time() + update_timeout
                staged = False
                check_completed = False
                while time.time() < deadline:
                    update_state = incus_api(ip, "/os/1.0/system/update")
                    if update_state:
                        state = update_state.get("metadata", {}).get("state", {})
                        needs_reboot = state.get("needs_reboot", False)
                        status_text = state.get("status", "")
                        if needs_reboot:
                            click.echo(f"[{hostname}]   Update staged (needs_reboot=true)")
                            staged = True
                            break
                        if "completed" in status_text.lower() and not check_completed:
                            check_completed = True
                            prob, _, det = _check_debug_log_for_problems(remote_name)
                            if prob:
                                raise Exception(
                                    f"Update check completed but version marked PROBLEMATIC. "
                                    f"Node needs reinstall to clear this state. Log: {det}"
                                )
                            click.echo(f"[{hostname}]   Check completed, waiting for download...")
                    remaining = int(deadline - time.time())
                    if remaining > 0 and remaining % 60 < 16:
                        click.echo(f"[{hostname}]   ... waiting ({remaining}s remaining, status={status_text})")
                    time.sleep(15)

                if not staged:
                    prob, _, det = _check_debug_log_for_problems(remote_name)
                    if prob:
                        raise Exception(
                            f"Update version marked as PROBLEMATIC by IncusOS. Node needs reinstall. Log: {det}"
                        )
                    raise Exception(f"Update did not stage within {update_timeout}s (needs_reboot never became true)")

            # _temp_provider exited cleanly here → provider restored to
            # whatever the node was on before (e.g. "local").

            # Step 7: Reboot via CLI (graceful -- required for A/B partition swap)
            click.echo(f"[{hostname}] Rebooting via IncusOS CLI (A/B partition swap)...")
            ok, stdout, stderr = incus_cmd(
                ["admin", "os", "system", "reboot", f"{remote_name}:"],
                timeout=30,
                stdin_data="yes\n",
            )
            if not ok:
                click.echo(f"[{hostname}]   CLI reboot failed: {stderr.strip()}")
                click.echo(f"[{hostname}]   Falling back to Redfish power cycle...")
                from sddc.commands.rescue.boot_install import power_cycle_node

                client = nctx.get_client(node)
                ok2, detail = power_cycle_node(client)
                if not ok2:
                    raise Exception(f"Both CLI reboot and Redfish failed: {detail}")
                click.echo(f"[{hostname}]   {detail}")
            else:
                click.echo(f"[{hostname}]   Reboot initiated")

            # Step 8: Wait for API and verify version changed
            click.echo(f"[{hostname}] Waiting for API (timeout: {api_timeout}s)...")
            time.sleep(30)
            api_deadline = time.time() + api_timeout
            while time.time() < api_deadline:
                os_info2 = incus_api(ip, "/os/1.0")
                if os_info2:
                    env2 = os_info2.get("metadata", {}).get("environment", {})
                    ver2 = env2.get("os_version", "")
                    if ver2 and ver2 != original_version:
                        new_version = ver2
                        break
                    elif ver2:
                        click.echo(f"[{hostname}]   API up but version unchanged ({ver2}), waiting...")
                remaining = int(api_deadline - time.time())
                if remaining > 0 and remaining % 60 < 16:
                    click.echo(f"[{hostname}]   ... waiting ({remaining}s remaining)")
                time.sleep(15)

            if not new_version:
                raise Exception(f"API did not come up with new version within {api_timeout}s")

            # Step 9: Post-update health check
            click.echo(f"[{hostname}] Post-update health check...")
            prob, backup, det = _check_debug_log_for_problems(remote_name)
            if backup:
                raise Exception(
                    f"Update applied but node booted from BACKUP image -- "
                    f"update was rolled back. Node needs reinstall. "
                    f"Version shows {new_version} but may be inconsistent."
                )

            click.echo(f"[{hostname}] Updated: {original_version} -> {new_version}")
            results.append(
                {
                    "node": node.hostname,
                    "success": True,
                    "data": {
                        "message": f"Updated {original_version} -> {new_version}",
                        "old_version": original_version,
                        "new_version": new_version,
                    },
                }
            )

        except Exception as e:
            click.echo(f"[{hostname}] ERROR: {e}")
            # Provider restoration is handled by the _temp_provider
            # context manager's finally block (and journal recovery on a
            # mid-flight crash). No manual restore needed here.
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": str(e),
                }
            )

    # Summary
    click.echo(f"\n{'=' * 60}")
    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)
