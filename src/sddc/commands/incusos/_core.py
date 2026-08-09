"""Pure helpers + constants for the incusos command package.

No Click commands live here - only the configuration accessors,
hardware-expectation constants, low-level API/CLI wrappers, the
provider-journal helpers and the airgap staging helpers shared by
multiple command submodules.
"""

import contextlib
import json
import os
import re
import subprocess

import click

from sddc.config import ConfigError, load_cluster_config
from sddc.output import SddcError
from sddc.tools.incus import incus_api, incus_cmd

INCUSOS_IMAGE_BASE_URL = "https://images.linuxcontainers.org/os"


def _get_prov_config(config_dir=None):
    """Load provisioning config from cluster-config.json with defaults."""
    try:
        config = load_cluster_config(config_dir)
    except ConfigError:
        config = {}
    prov = config.get("provisioning", {})
    return {
        "server": prov.get("server", config.get("cluster", {}).get("gateway", "10.10.1.1")),
        "api_port": config.get("incus", {}).get("api_port", 8443),
        "dir": prov.get("dir", "/var/www/html/provisioning/incusos"),
        "image_dir": prov.get("image_dir", "/var/www/html/images"),
        "mirror_dir": prov.get("mirror_dir", "/var/www/html/incusos-mirror"),
    }


# Module-level defaults for backward compat (resolved lazily)
_prov = None


def _prov_cfg():
    global _prov
    if _prov is None:
        _prov = _get_prov_config()
    return _prov


# Expose constants as functions for backward compat in this file
def _api_port():
    return _prov_cfg()["api_port"]


def _image_dir():
    return _prov_cfg()["image_dir"]


def _mirror_dir():
    return _prov_cfg()["mirror_dir"]


# Expected hardware for SuperMicro E200-8D nodes
EXPECTED_CPU_MODEL_SUBSTR = "D-1528"
EXPECTED_CPU_CORES = 6
EXPECTED_SATA_DISK = "sda"
EXPECTED_SATA_MIN_GB = 50
EXPECTED_NVME_COUNT = 2
EXPECTED_NVME_MIN_GB = 800
EXPECTED_NIC_MGMT = "eno1"
EXPECTED_NIC_STORAGE = "eno3"


def _curl_incus_api(ip, endpoint="/1.0"):
    """Query the Incus API via curl (unauthenticated, for basic connectivity)."""
    try:
        result = subprocess.run(
            ["curl", "-sk", "--connect-timeout", "5", "--max-time", "10", f"https://{ip}:{_api_port()}{endpoint}"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode == 0 and result.stdout.strip():
            return True, json.loads(result.stdout)
        return False, f"curl failed (rc={result.returncode}): {result.stderr.strip()}"
    except json.JSONDecodeError as e:
        return False, f"Invalid JSON response: {e}"
    except subprocess.TimeoutExpired:
        return False, "Connection timed out"
    except Exception as e:
        return False, str(e)


def _check(checks, name, status, detail, **kwargs):
    """Add a check result to the checks dict."""
    entry = {"status": status, "detail": detail}
    entry.update(kwargs)
    checks[name] = entry
    return status == "PASS"


def _fetch_available_versions():
    """Fetch list of available IncusOS versions from the upstream image server."""
    result = subprocess.run(
        ["curl", "-sfL", f"{INCUSOS_IMAGE_BASE_URL}/"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        return []
    return sorted(re.findall(r'href="(\d{12})/"', result.stdout))


# Application packages required by the airgap (RESCUE_DATA) install path.
# These get staged even if upstream's update.json doesn't list them, so a
# fully-disconnected install media can carry everything Operations Center
# needs to bootstrap. operations-center.raw.gz is the new addition for
# the Phase 1 airgap groundwork; the IncusOS upstream publishes it under
# os/<version>/x86_64/.
AIRGAP_REQUIRED_APPS = ["operations-center.raw.gz"]


def _stage_airgap_layout(version_dir, airgap_stage_dir, app_version):
    """Lay out the RESCUE_DATA-shaped tree from a populated mirror dir.

    Target shape (from the IncusOS community airgap thread):
        <airgap_stage_dir>/update/update.sjson
        <airgap_stage_dir>/update/x86_64/<every airgap app .raw.gz>

    We hard-link from the mirror to keep the staging dir cheap; if hard
    linking fails (cross-filesystem), we fall back to copy.
    """
    update_sjson_src = os.path.join(version_dir, "..", "update.sjson")
    update_sjson_src = os.path.normpath(update_sjson_src)
    if not os.path.exists(update_sjson_src):
        raise SddcError(
            f"Cannot stage airgap layout: update.sjson missing at {update_sjson_src}. "
            "Re-run mirror-apps without --airgap-stage first to populate the mirror."
        )

    target_meta_dir = os.path.join(airgap_stage_dir, "update")
    target_apps_dir = os.path.join(target_meta_dir, "x86_64")
    os.makedirs(target_apps_dir, exist_ok=True)

    target_sjson = os.path.join(target_meta_dir, "update.sjson")
    _link_or_copy(update_sjson_src, target_sjson)
    click.echo(f"  staged: update.sjson → {target_sjson}")

    missing = []
    for app_name in AIRGAP_REQUIRED_APPS:
        src = os.path.join(version_dir, app_name)
        dst = os.path.join(target_apps_dir, app_name)
        if not os.path.exists(src):
            missing.append(app_name)
            continue
        _link_or_copy(src, dst)
        click.echo(f"  staged: {app_name} → {dst}")

    if missing:
        raise SddcError(
            f"Airgap stage incomplete: missing {missing} in mirror at {version_dir}. "
            f"These are AIRGAP_REQUIRED_APPS - re-run mirror-apps for version {app_version}."
        )

    click.echo(f"\nAirgap layout staged at: {airgap_stage_dir}")
    click.echo("Next step: 'sddc incusos verify-airgap-stage --stage <dir>' to validate, then")
    click.echo("'sddc incusos generate-iso --airgap --stage <dir>' to embed RESCUE_DATA.")


def _link_or_copy(src, dst):
    """Hard-link src → dst, or copy if the link fails (e.g. cross-FS)."""
    if os.path.exists(dst):
        try:
            if os.path.samefile(src, dst):
                return
        except OSError:
            pass
        os.remove(dst)
    try:
        os.link(src, dst)
    except OSError:
        import shutil

        shutil.copy2(src, dst)


RECOVERY_KEYS_DIR = os.path.expanduser("~/.config/sddc-cli")
RECOVERY_KEYS_FILE = os.path.join(RECOVERY_KEYS_DIR, "recovery-keys.json")


def _ensure_remote(remote_name, ip, port=8443):
    """Ensure an Incus remote exists for the given name/IP."""
    ok, stdout, stderr = incus_cmd(["remote", "list", "--format", "json"], timeout=15)
    if not ok:
        return
    remotes = json.loads(stdout) if stdout.strip() else {}
    if remote_name not in remotes:
        incus_cmd(
            ["remote", "add", remote_name, f"https://{ip}:{port}", "--accept-certificate"],
            timeout=30,
        )


def _check_debug_log_for_problems(remote_name):
    """Check incus-osd debug log for problematic/backup boot warnings.

    Returns (is_problematic, booted_from_backup, details) tuple.
    """
    ok, stdout, stderr = incus_cmd(
        ["admin", "os", "debug", "log", f"{remote_name}:", "-u", "incus-osd", "-n", "50"],
        timeout=30,
    )
    if not ok:
        return False, False, "Could not read debug log"

    problematic = False
    backup_boot = False
    details = []
    for line in stdout.strip().split("\n"):
        if "identified as problematic" in line:
            problematic = True
            details.append(line.strip())
        if "Booted from backup" in line:
            backup_boot = True
            details.append(line.strip())
    return problematic, backup_boot, "; ".join(details) if details else ""


INCUSOS_API_PORT_UPDATE = _api_port()


# ---------------------------------------------------------------------------
# Provider state - durable, concurrency-safe (see sddc.provider_journal)
# ---------------------------------------------------------------------------


def _read_provider_config(ip):
    """Return the node's current provider config dict, or raise."""
    resp = incus_api(ip, "/os/1.0/system/provider")
    if resp is None:
        raise Exception(f"Cannot read provider config at {ip}:{_api_port()}")
    return resp.get("metadata", {}).get("config", {}) or {}


def _put_provider_config(ip, config):
    """PUT a provider config; raise on failure."""
    resp = incus_api(ip, "/os/1.0/system/provider", method="PUT", payload={"config": config})
    if resp is None:
        raise Exception(f"Failed to PUT provider config on {ip}:{_api_port()}")


def _read_update_config(ip):
    resp = incus_api(ip, "/os/1.0/system/update")
    if resp is None:
        raise Exception(f"Cannot read update config at {ip}:{_api_port()}")
    return resp.get("metadata", {}).get("config", {}) or {}


def _put_update_config(ip, config):
    resp = incus_api(ip, "/os/1.0/system/update", method="PUT", payload={"config": config})
    if resp is None:
        raise Exception(f"Failed to PUT update config on {ip}:{_api_port()}")


@contextlib.contextmanager
def _temp_provider(node_name, ip, target_name):
    """Flip a node's provider to ``target_name`` for the body, then restore.

    Uses a per-node lock + on-disk journal from sddc.provider_journal so
    a crash, SIGKILL, or host reboot mid-flip leaves a recoverable
    record. Callers use it as::

        with _temp_provider(node.hostname, ip, "images"):
            # node now on "images" provider; do the update download
            ...
        # node restored to its prior provider here
    """
    from sddc import provider_journal as pj

    with pj.acquire_provider_lock(node_name):
        prev_config = _read_provider_config(ip)
        prev_name = prev_config.get("name", "")
        if prev_name == target_name:
            # Nothing to flip, but still take the lock to serialise with
            # any concurrent caller. Don't write a journal - there's
            # nothing to restore.
            yield prev_config
            return

        pj.write_entry(
            node_name,
            target=target_name,
            prev_config=prev_config,
            observed_config=prev_config,
        )
        try:
            _put_provider_config(ip, {"name": target_name})
            yield prev_config
        finally:
            try:
                _put_provider_config(ip, prev_config)
            finally:
                # Always clear the journal - even if restore failed,
                # the caller is about to error out and the operator
                # will see it via ``status`` / ``reconcile-provider``.
                pj.clear_entry(node_name)
