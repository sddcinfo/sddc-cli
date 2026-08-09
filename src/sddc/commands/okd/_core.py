"""sddc okd - community-OKD 3-node compact HCI cluster.

Codified, idempotent automation for a "production-designed testing"
OKD-SCOS compact cluster (3 schedulable control-plane nodes, 0 workers)
on the Supermicro SYS-5019D-FN8TP nodes, with Rook-Ceph (two CRUSH
device classes), MetalLB and upstream KubeVirt+CDI. Community/free only
- OKD not paid OpenShift, Rook-Ceph not ODF, upstream KubeVirt not the
Red Hat HCO.

Modelled phase-for-phase on ``sddc dapo``: every subcommand is
idempotent and safe to re-run after a partial failure; persisted
artifacts go to ``~/.sddc/okd/`` (mode 0700); no runtime "latest" -
versions come from the committed ``config/okd-matrix.json`` and are
resolved to immutable digests in ``~/.sddc/okd/versions.lock.json``.

This module lands incrementally; current surface:
    sddc okd bootstrap-tools  - P0: pin oc/installer + resolve image digests
    sddc okd preflight        - P0: DNS / VIP / NTP / BMC / disk gate
    sddc okd config-init      - P1: additive clusters.okd-lab block
    sddc okd gen-iso          - P2: render install/agent config → agent ISO
    sddc okd boot             - P3: SMC virtual-media mount + boot the 3 nodes
    sddc okd wait-bootstrap   - P4: wait for agent bootstrap-complete
    sddc okd approve-csrs     - P5: identity-validated CSR approval
    sddc okd wait-install     - P6: wait for install-complete + persist auth
    sddc okd post-install     - P7: assert schedulable masters + registry
    sddc okd capacity-policy  - P8: master reservation + VM ns quota
    sddc okd deploy-ceph      - P9: Optane layout + Rook-Ceph (fast/bulk)
    sddc okd deploy-metallb   - P10: MetalLB operator + L2 pool
    sddc okd deploy-kubevirt  - P11: upstream KubeVirt + CDI (pinned)
    sddc okd verify           - P12: end-to-end read-only smoke
    sddc okd up               - orchestrate P0→P12 (cold start)
"""

from __future__ import annotations

import datetime
import hashlib
import ipaddress
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path

import click

import sddc.commands.okd as _okd_pkg
from sddc.config import DEFAULT_CONFIG_DIR, ConfigError, load_cluster_config, load_nodes
from sddc.output import SddcError
from sddc.tools.openshift import oc_cmd


def get_credential(key: str):
    """Resolve via the ``sddc.commands.okd`` package so tests that
    ``monkeypatch.setattr(okd_mod, "get_credential", ...)`` take effect
    in every okd submodule (preserves the pre-split single-module
    monkeypatch contract).
    """
    return _okd_pkg.get_credential(key)


# Rook-Ceph layout constants.
ROOK_NS = "rook-ceph"
VM_NS = "okd-vms"  # default KubeVirt VM namespace (quota'd in P8)
ETCD_NS_GIB = 32  # Optane NS1 reserved for the day-2 etcd relocation

# Persisted-artifact root - mirrors the ~/.sddc/dap/ pattern.
SDDC_OKD_DIR = Path.home() / ".sddc" / "okd"
VERSIONS_LOCK = SDDC_OKD_DIR / "versions.lock.json"
# Agent-installer asset dir (openshift-install consumes its inputs, so
# we build in a scratch dir and keep stable copies + an inputs hash).
AGENT_DIR = SDDC_OKD_DIR / "agent"
# Community/free fake pull secret (base64 of "fake:fake") - OKD accepts
# this; a real Red Hat secret is neither needed nor wanted here.
_FAKE_PULL_SECRET = '{"auths":{"fake":{"auth":"ZmFrZTpmYWtl"}}}'
# Persisted cluster credentials (mode 0700) after install-complete.
AUTH_DIR = SDDC_OKD_DIR / "auth"

# CSR signer/requestor identities (bare-metal kubelet bootstrap).
_CLIENT_SIGNER = "kubernetes.io/kube-apiserver-client-kubelet"
_SERVING_SIGNER = "kubernetes.io/kubelet-serving"
_BOOTSTRAPPER_USER = "system:serviceaccount:openshift-machine-config-operator:node-bootstrapper"
_BOOTSTRAPPER_GROUP = "system:node-bootstrapper"

OKD_CLUSTER = "okd-lab"

# The 3 Supermicro nodes used for the compact cluster (the 4th lab node
# is intentionally left out - compact = exactly 3 control-plane).
OKD_NODE_HOSTNAMES = ("console-node1", "console-node2", "console-node3")


# ---------------------------------------------------------------------------
# Pure helpers (hermetic - unit-tested without network / a real cluster)
# ---------------------------------------------------------------------------


def _ensure_private_dir(path: Path) -> Path:
    """mkdir -p mode 0700 (idempotent); tighten if it already exists."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def load_okd_matrix(config_dir: str | None = None) -> dict:
    """Load the committed OKD compatibility matrix."""
    path = Path(config_dir or DEFAULT_CONFIG_DIR) / "okd-matrix.json"
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError as e:
        raise SddcError(f"okd-matrix.json not found at {path}") from e
    except json.JSONDecodeError as e:
        raise SddcError(f"okd-matrix.json is not valid JSON: {e}") from e
    if data.get("schema") != 1 or not isinstance(data.get("matrix"), dict):
        raise SddcError("okd-matrix.json must be schema 1 with a 'matrix' object")
    return data


def select_matrix_row(matrix: dict, okd_version: str | None) -> tuple[str, dict]:
    """Pick the matrix row to build (explicit > default_okd)."""
    name = okd_version or matrix.get("default_okd")
    rows = matrix["matrix"]
    if not name:
        raise SddcError("no --okd-version given and okd-matrix.json has no default_okd")
    if name not in rows:
        raise SddcError(f"unknown OKD version {name!r}; matrix has: {sorted(rows)}")
    return name, rows[name]


def matrix_image_refs(row: dict) -> dict[str, str]:
    """Every explicitly-declared container image in a matrix row.

    Operator/manifest YAMLs carry many more images transitively; those
    are resolved from the fetched manifests at bootstrap time. This
    returns the ones the matrix itself names so they can be digest-pinned
    and so a missing pin is caught early.
    """
    refs: dict[str, str] = {}
    rc = row.get("rook_ceph", {})
    if rc.get("operator_image"):
        refs["rook_ceph.operator"] = rc["operator_image"]
    if rc.get("ceph_image"):
        refs["rook_ceph.ceph"] = rc["ceph_image"]
    if row.get("okd", {}).get("release_image"):
        refs["okd.release"] = row["okd"]["release_image"]
    return refs


def _manifest_image_refs(url: str, timeout: int = 60) -> list[str]:
    """Fetch a manifest YAML and return every ``image:`` reference."""
    import urllib.request

    refs: list[str] = []
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310
            text = resp.read().decode("utf-8", "replace")
    except Exception as e:
        raise SddcError(f"cannot fetch manifest {url}: {e}") from e
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("- image:"):
            line = line[2:].strip()
        if line.startswith("image:"):
            val = line.split(":", 1)[1].strip().strip("'\"")
            if val and not val.startswith("{{"):
                refs.append(val)
    return refs


def dns_forward(host: str) -> str | None:
    """First A/AAAA for host, or None."""
    try:
        return str(socket.getaddrinfo(host, None)[0][4][0])
    except socket.gaierror, OSError, IndexError:
        return None


def dns_ptr(ip: str) -> str | None:
    """Reverse (PTR) name for ip, or None."""
    try:
        return socket.gethostbyaddr(ip)[0]
    except socket.herror, socket.gaierror, OSError:
        return None


def ip_responds_to_ping(ip: str, timeout_s: int = 1) -> bool:
    """True if ip answers one ICMP echo (used to assert VIPs are FREE)."""
    try:
        r = subprocess.run(
            ["ping", "-c", "1", "-W", str(timeout_s), ip],
            capture_output=True,
            text=True,
            timeout=timeout_s + 3,
        )
        return r.returncode == 0
    except subprocess.TimeoutExpired, OSError:
        return False


# ---------------------------------------------------------------------------
# Config / inventory model (P1)
# ---------------------------------------------------------------------------


def _default_okd_block(config_dir: str | None) -> dict:
    """Build the additive clusters.okd-lab block from nodes.json + lab net.

    Network defaults are derived from the existing management network so
    the OKD cluster sits on the same L2 as the lab; VIPs/pool follow the
    approved plan decisions (API .40, Ingress .41, MetalLB .42-.49) and
    are all overridable.
    """
    try:
        base = load_cluster_config(config_dir, cluster="lab-current")
        mgmt = base.get("networks", {}).get("management", {})
        domain = base.get("cluster", {}).get("domain", "sddc.info")
        gateway = mgmt.get("gateway", "10.10.1.1")
        subnet = mgmt.get("subnet", "10.10.1.0/24")
        dns = base.get("cluster", {}).get("dns", gateway)
    except ConfigError:
        domain, gateway, subnet, dns = "sddc.info", "10.10.1.1", "10.10.1.0/24", "10.10.1.1"

    net = ipaddress.ip_network(subnet, strict=False)
    base3 = ".".join(str(net.network_address).split(".")[:3])

    nodes = {n.hostname: n for n in load_nodes(config_dir)}
    okd_nodes = []
    for idx, hn in enumerate(OKD_NODE_HOSTNAMES):
        n = nodes.get(hn)
        if n is None:
            raise SddcError(f"{hn} missing from nodes.json - cannot init {OKD_CLUSTER}")
        okd_nodes.append(
            {
                "name": n.os_hostname or f"node{idx + 1}",
                "bmc_ip": n.console_ip,
                "os_mac": n.os_mac,
                "os_ip": n.os_ip,
                # rootDeviceHints MUST point at the 256GB M.2 (NOT the
                # Optane / EVO). Discovered + reported by `sddc okd
                # preflight`; left empty here so it is a conscious,
                # reviewed value rather than a wrong guess.
                "root_device_hint": {},
            }
        )

    # Reuse the lab's existing HTTP image root so a node's BMC can pull
    # the agent ISO (same place Talos/IncusOS images are already served).
    try:
        prov = base.get("provisioning", {})
        img = base.get("images", {})
        iso_http_dir = prov.get("image_dir", "/var/www/html/images")
        iso_http_base = img.get("http_base", f"http://{gateway}/images")
    except Exception:
        iso_http_dir, iso_http_base = "/var/www/html/images", f"http://{gateway}/images"

    return {
        "cluster": {"name": "okd-lab", "domain": domain, "gateway": gateway, "dns": dns},
        "networks": {"management": {"subnet": subnet, "gateway": gateway, "mtu": 1500}},
        "okd": {
            "okd_version": "4.21",
            "base_domain": domain,
            "cluster_name": "okd",
            "machine_cidr": subnet,
            "cluster_network": "10.128.0.0/14",
            "cluster_network_host_prefix": 23,
            "service_network": "172.30.0.0/16",
            "api_vip": f"{base3}.40",
            "ingress_vip": f"{base3}.41",
            "rendezvous_ip": okd_nodes[0]["os_ip"],
            "ntp": gateway,
            "etcd_placement": "optane-day2",
            "metallb": {"pool_start": f"{base3}.42", "pool_end": f"{base3}.49"},
            "iso": {"http_dir": iso_http_dir, "http_base": iso_http_base, "filename": "okd-agent.iso"},
            "nodes": okd_nodes,
        },
    }


def _deep_merge_keep(dst: dict, src: dict) -> dict:
    """Merge src into dst WITHOUT overwriting existing dst values.

    Idempotent config-init: re-running fills only missing keys, so an
    operator's hand-edited VIP / root_device_hint is never clobbered.
    """
    for k, v in src.items():
        if k not in dst:
            dst[k] = v
        elif isinstance(dst[k], dict) and isinstance(v, dict):
            _deep_merge_keep(dst[k], v)
    return dst


def _bmc_client(node):
    """Redfish client for a node's BMC (DAPO_BMC_PASSWORD then REDFISH_*)."""
    from sddc.config import load_credentials
    from sddc.tools.redfish import RedfishClient

    bmc_pw = get_credential("DAPO_BMC_PASSWORD")
    attempts = []
    if bmc_pw:
        attempts.append(("admin", bmc_pw))
    try:
        ru, rp = load_credentials()
        if ru and rp:
            attempts.append((ru, rp))
    except ConfigError:
        pass
    if not attempts:
        raise SddcError("No BMC credentials (DAPO_BMC_PASSWORD or REDFISH_*) - set with `sddc creds set`.")
    last = None
    for user, pw in attempts:
        try:
            c = RedfishClient(node.console_ip, user, pw)
            c.get("/redfish/v1/Systems/1")
            return c
        except Exception as e:
            last = e
    raise SddcError(f"BMC unreachable at {node.console_ip}: {last}")


def ip_in(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def _have_bmc_creds() -> bool:
    if get_credential("DAPO_BMC_PASSWORD"):
        return True
    from sddc.config import load_credentials

    try:
        u, p = load_credentials()
        return bool(u and p)
    except ConfigError:
        return False


def _redfish_nvme_drives(client) -> list[dict]:
    """Enumerate NVMe drives from a node's Redfish Storage collection."""
    drives: list[dict] = []
    try:
        storage = client.get("/redfish/v1/Systems/1/Storage")
    except Exception:
        return drives
    for m in storage.get("Members", []):
        try:
            ctrl = client.get(m["@odata.id"])
        except Exception:
            continue
        for dref in ctrl.get("Drives", []):
            try:
                d = client.get(dref["@odata.id"])
            except Exception:
                continue
            proto = (d.get("Protocol") or "").upper()
            cap = d.get("CapacityBytes") or 0
            if proto == "NVME" or "NVME" in (d.get("MediaType") or "").upper():
                drives.append(
                    {
                        "model": d.get("Model") or d.get("Name") or "?",
                        "serial": d.get("SerialNumber") or "",
                        "gb": round(cap / 1e9) if cap else 0,
                    }
                )
    return drives


def _require_lock() -> dict:
    """Load versions.lock.json or fail with the exact remediation."""
    if not VERSIONS_LOCK.exists():
        raise SddcError("versions.lock.json missing - run `sddc okd bootstrap-tools` first.")
    try:
        return json.loads(VERSIONS_LOCK.read_text())
    except json.JSONDecodeError as e:
        raise SddcError(f"versions.lock.json is corrupt ({e}) - re-run `sddc okd bootstrap-tools --refresh`.") from e


def _okd_cfg() -> dict:
    """The clusters.okd-lab `okd` sub-block or the exact remediation."""
    try:
        cfg = load_cluster_config(cluster=OKD_CLUSTER)
    except ConfigError as e:
        raise SddcError(f"{e} - run `sddc okd config-init` first.") from e
    if "okd" not in cfg:
        raise SddcError("clusters.okd-lab has no 'okd' block - run `sddc okd config-init`.")
    return cfg["okd"]


def _pull_secret() -> str:
    secret = get_credential("OKD_PULL_SECRET")
    return secret if secret else _FAKE_PULL_SECRET


def _inputs_hash(install_cfg: str, agent_cfg: str, okd_version: str) -> str:
    h = hashlib.sha256()
    h.update(install_cfg.encode())
    h.update(b"\0")
    h.update(agent_cfg.encode())
    h.update(b"\0")
    h.update(okd_version.encode())
    return h.hexdigest()


def _publish_iso(o: dict) -> str:
    """Copy the agent ISO into the lab HTTP root; return its URL."""
    iso_path = AGENT_DIR / "agent.x86_64.iso"
    if not iso_path.exists():
        raise SddcError("agent ISO missing - run `sddc okd gen-iso` first.")
    iso_cfg = o["iso"]
    http_dir = Path(iso_cfg["http_dir"])
    dest = http_dir / iso_cfg["filename"]
    try:
        http_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(iso_path, dest)
    except PermissionError:
        rc = subprocess.run(
            ["sudo", "-n", "cp", str(iso_path), str(dest)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if rc.returncode != 0:
            raise SddcError(
                f"cannot publish ISO to {dest} ({rc.stderr.strip()}); copy it there manually and re-run."
            ) from None
    return f"{iso_cfg['http_base'].rstrip('/')}/{iso_cfg['filename']}"


def _kubeconfig() -> str:
    """The agent-installer kubeconfig, or the exact remediation."""
    kc = AGENT_DIR / "build" / "auth" / "kubeconfig"
    if not kc.exists():
        raise SddcError("installer kubeconfig missing - run `sddc okd gen-iso` + `sddc okd boot` first.")
    return str(kc)


def _cluster_kubeconfig() -> str:
    """Persisted post-install kubeconfig, or the exact remediation."""
    kc = AUTH_DIR / "kubeconfig"
    if not kc.exists():
        raise SddcError("cluster kubeconfig missing - run `sddc okd wait-install` first.")
    return str(kc)


def _oc_debug(kc: str, node_name: str, script: str, timeout: int = 120) -> tuple[bool, str, str]:
    """Run a host-context command on a node via `oc debug node/`."""
    return oc_cmd(
        ["debug", f"node/{node_name}", "--quiet", "--", "chroot", "/host", "bash", "-c", script],
        timeout=timeout,
        kubeconfig=kc,
    )


def discover_data_devices(kc: str, node_name: str) -> dict:
    """Host-context lsblk → {'fast': {...}, 'bulk': {...}} by stable by-id.

    Matches the P4800X and 960 EVO by model, then resolves a stable
    /dev/disk/by-id path on the node (never trusts a BMC udev mapping).
    """
    ok, out, err = _oc_debug(kc, node_name, "lsblk -dn -b -o NAME,MODEL,SERIAL,SIZE,TYPE -J")
    if not ok:
        raise SddcError(f"{node_name}: lsblk failed: {err.strip()[:200]}")
    try:
        blk = json.loads(out)
    except json.JSONDecodeError as e:
        raise SddcError(f"{node_name}: unparseable lsblk JSON: {e}") from e

    found: dict[str, dict] = {}
    for d in blk.get("blockdevices", []):
        if d.get("type") != "disk":
            continue
        cls = classify_data_device(d.get("model", ""))
        if not cls:
            continue
        name = d["name"]
        iok, iout, _ = _oc_debug(
            kc,
            node_name,
            f'for l in /dev/disk/by-id/*; do [ "$(readlink -f $l)" = /dev/{name} ] && echo $l; done | '
            "grep -E 'nvme-(eui|nvme)' | head -1",
        )
        by_id = iout.strip().splitlines()[-1].strip() if iok and iout.strip() else ""
        found[cls] = {
            "device": f"/dev/{name}",
            "model": d.get("model", ""),
            "serial": d.get("serial", ""),
            "size_gib": round(int(d.get("size", 0)) / (1024**3)),
            "by_id": by_id,
        }
    return found


def pin_manifest(text: str, locked_images: dict[str, str]) -> str:
    """Rewrite every ``image:`` to its locked digest (pure, testable).

    The lock map is repo→repo@sha256. Any image whose repo is not in the
    lock is left as-is here; bootstrap-tools already failed the build if
    a referenced image could not be pinned, so by deploy time every
    operator image resolves.
    """
    by_repo = {v.split("@", 1)[0]: v for v in locked_images.values() if "@sha256:" in v}
    out = []
    for line in text.splitlines():
        s = line.strip()
        prefix = line[: len(line) - len(line.lstrip())]
        dash = ""
        body = s
        if s.startswith("- image:"):
            dash, body = "- ", s[2:].strip()
        if body.startswith("image:"):
            ref = body.split(":", 1)[1].strip().strip("'\"")
            repo = ref.split("@", 1)[0].split(":", 1)[0]
            if repo in by_repo:
                out.append(f"{prefix}{dash}image: {by_repo[repo]}")
                continue
        out.append(line)
    return "\n".join(out)


def _apply_pinned_url(kc: str, url: str, lock: dict, label: str, timeout: int = 180) -> None:
    """Fetch a manifest URL, digest-pin its images, then `oc apply`."""
    import urllib.request

    try:
        with urllib.request.urlopen(url, timeout=60) as resp:  # noqa: S310
            text = resp.read().decode("utf-8", "replace")
    except Exception as e:
        raise SddcError(f"cannot fetch {label} manifest {url}: {e}") from e
    pinned = pin_manifest(text, lock["images"])
    ok, _, err = oc_cmd(["apply", "-f", "-"], timeout=timeout, input_data=pinned, kubeconfig=kc)
    if not ok:
        raise SddcError(f"applying {label} failed: {err.strip()[:300]}")
    click.echo(f"  [APPLIED] {label} (images digest-pinned)")


def etcd_optane_eligible_at(history_completion_iso: str | None) -> str:
    """install-complete + 24h (the earliest a safe etcd backup can run)."""
    if not history_completion_iso:
        return "unknown (clusterversion history has no completed entry yet)"
    try:
        t = datetime.datetime.fromisoformat(history_completion_iso.replace("Z", "+00:00"))
    except ValueError:
        return f"unknown (unparseable completionTime {history_completion_iso!r})"
    return (t + datetime.timedelta(hours=24)).isoformat()


def _sddc_bin() -> str:
    return shutil.which("sddc") or "sddc"


from sddc.commands.okd._helpers import (  # noqa: F401
    _classify_csr,
    _expected_node_identities,
    _parse_csr,
    classify_data_device,
    device_signature_decision,
    optane_layout_plan,
)
