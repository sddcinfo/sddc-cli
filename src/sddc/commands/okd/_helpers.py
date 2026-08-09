"""Pure, hermetic okd helpers: CSR identity validation + device decisions.

Split out of ``._core`` to keep every module under the hard
file-size limit. These functions take no I/O and are unit-tested
without a network or a real cluster.
"""

from __future__ import annotations

import base64
import re
import subprocess

from sddc.commands.okd._core import (
    _BOOTSTRAPPER_GROUP,
    _BOOTSTRAPPER_USER,
    _CLIENT_SIGNER,
    _SERVING_SIGNER,
    ETCD_NS_GIB,
)
from sddc.output import SddcError


def _expected_node_identities(o: dict) -> dict[str, dict]:
    """Allow-list keyed by node name → permitted CN / SAN values.

    Built strictly from cluster-config (which is seeded from nodes.json)
    so a kubelet that is not one of our 3 expected hosts can never have
    its CSR approved.
    """
    cname, base = o["cluster_name"], o["base_domain"]
    ids: dict[str, dict] = {}
    for n in o["nodes"]:
        name = n["name"]
        ids[name] = {
            "cn": f"system:node:{name}",
            "user": f"system:node:{name}",
            "dns": {name, f"{name}.{cname}.{base}"},
            "ip": {n["os_ip"]},
        }
    return ids


def _parse_csr(request_b64: str) -> tuple[str, list[str], list[str]]:
    """(CN, SAN-DNS, SAN-IP) for a base64 PEM CSR via openssl (no deps)."""
    try:
        pem = base64.b64decode(request_b64)
    except (ValueError, TypeError) as e:
        raise SddcError(f"unparseable CSR request payload: {e}") from e
    try:
        r = subprocess.run(
            ["openssl", "req", "-noout", "-subject", "-text"],
            input=pem,
            capture_output=True,
            timeout=15,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        raise SddcError(f"openssl unavailable for CSR validation: {e}") from e
    text = r.stdout.decode("utf-8", "replace")
    m = re.search(r"subject=.*?CN\s*=\s*([^,\n/]+)", text)
    cn = m.group(1).strip() if m else ""
    dns: list[str] = []
    ips: list[str] = []
    san = re.search(r"Subject Alternative Name:\s*\n\s*(.+)", text)
    if san:
        for tok in san.group(1).split(","):
            tok = tok.strip()
            if tok.startswith("DNS:"):
                dns.append(tok[4:].strip())
            elif tok.startswith("IP Address:"):
                ips.append(tok[len("IP Address:") :].strip())
    return cn, dns, ips


def _classify_csr(csr: dict, ids: dict[str, dict]) -> tuple[str, str]:
    """Return (decision, reason).

    decision ∈ {"client", "serving", "reject"}. ``reject`` is a HARD
    failure - an unexpected kubelet/serving CSR is never auto-approved.
    """
    spec = csr.get("spec", {})
    signer = spec.get("signerName", "")
    user = spec.get("username", "")
    groups = set(spec.get("groups", []))
    cn, dns, ips = _parse_csr(spec.get("request", ""))

    if signer == _CLIENT_SIGNER:
        node = cn[len("system:node:") :] if cn.startswith("system:node:") else ""
        if user == _BOOTSTRAPPER_USER and _BOOTSTRAPPER_GROUP in groups and node in ids and cn == ids[node]["cn"]:
            return "client", f"client CSR for {node}"
        return "reject", f"client CSR identity mismatch (user={user} cn={cn})"

    if signer == _SERVING_SIGNER:
        node = user[len("system:node:") :] if user.startswith("system:node:") else ""
        if node not in ids:
            return "reject", f"serving CSR from unknown node user={user}"
        allowed = ids[node]
        bad_dns = [d for d in dns if d not in allowed["dns"]]
        bad_ip = [i for i in ips if i not in allowed["ip"]]
        if cn == allowed["cn"] and not bad_dns and not bad_ip and (dns or ips):
            return "serving", f"serving CSR for {node}"
        return "reject", f"serving CSR SAN mismatch for {node} (dns={bad_dns} ip={bad_ip})"

    return "reject", f"unrecognised signer {signer!r}"


def classify_data_device(model: str) -> str | None:
    """Map a drive model to its Ceph device class (pure, testable).

    Optane P4800X → 'fast' (low-latency/high-endurance block tier);
    Samsung 960 EVO → 'bulk' (capacity tier: CephFS + RGW + bulk RBD).
    """
    m = (model or "").upper()
    if "P4800X" in m or "OPTANE" in m:
        return "fast"
    if "960 EVO" in m or ("SAMSUNG" in m and "960" in m):
        return "bulk"
    return None


def optane_layout_plan(existing_ns_gib: list[int], etcd_placement: str) -> tuple[str, str]:
    """Decide the Optane namespace layout action (pure, testable).

    Returns (action, detail). action ∈ {exists, create-1ns, create-2ns,
    abort}. ``abort`` when the on-disk layout disagrees with the
    configured intent - we never silently re-namespace a device that may
    already hold data.
    """
    n = len(existing_ns_gib)
    if etcd_placement == "m2":
        if n == 1:
            return "exists", "single full ceph namespace present"
        if n == 0:
            return "create-1ns", "no namespaces - create one full ceph namespace"
        return "abort", f"etcd_placement=m2 wants 1 ns but device has {n} - refusing to re-namespace"
    # optane-day2: NS1 ~32G (reserved empty for day-2 etcd) + NS2 rest
    if n == 2:
        small = any(abs(g - ETCD_NS_GIB) <= 4 for g in existing_ns_gib)
        return (
            ("exists", "2 namespaces present (etcd-reserved + ceph)")
            if small
            else (
                "abort",
                f"2 namespaces present but none ~{ETCD_NS_GIB}GiB - manual review required",
            )
        )
    if n in (0, 1):
        return "create-2ns", f"create NS1 ~{ETCD_NS_GIB}GiB (reserved) + NS2 (ceph)"
    return "abort", f"unexpected {n} namespaces - manual review required"


def device_signature_decision(blkid_type: str, owned_by_healthy_cluster: bool) -> tuple[str, str]:
    """Never-wipe guard (pure, testable).

    clean → create OSD; signature owned by THIS healthy cluster →
    converge no-op; any other signature → abort (never auto-zap).
    """
    t = (blkid_type or "").strip().lower()
    if not t:
        return "create", "clean device"
    if owned_by_healthy_cluster:
        return "noop", f"{t} owned by this healthy CephCluster - converge"
    return "abort", f"device carries a {t} signature not owned by a healthy CephCluster - refusing to wipe"
