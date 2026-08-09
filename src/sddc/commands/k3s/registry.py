"""Static ClusterIP pin registry: the appliance-wide service-address contract.

Every host process that dials an in-cluster backend uses these constants; the
meeting-scribe and autosre Helm charts pin the same addresses via
``spec.clusterIP``, and ``sddc k3s validate`` enforces that the live cluster
matches this table. There is no dynamic resolve-then-mirror step anymore: the
IPs below ARE the contract.

Why these addresses are safe to pin:

- The GB10 k3s service-cidr is 10.96.0.0/12 (see ``_config._K3S_CONFIG_YAML``).
- The pins sit in the KEP-3070 lower band (10.96.0.0/24). Dynamic allocation
  prefers the upper band first, so collisions with auto-assigned ClusterIPs
  are LOW risk, but not zero: the deploy path checks each pin is free (or
  already ours) before helm runs (see :func:`validate_pins`).
- 10.96.0.1 (kubernetes) and 10.96.0.10 (kube-dns) are reserved by the
  cluster itself and are never used here.
- ``spec.clusterIP`` is immutable: re-pinning an existing Service requires a
  ``kubectl delete svc`` + recreate (helm recreates it pinned).

Deliberately NOT pinned (no host process dials them by constant IP):

- imagegen: reached via the documented ssh-tunnel recipe.
- repo-wiki: served on a hostPort.
- ai-gateway: addressed through cluster DNS.
- aidp-argo-controller: nothing dials it (metrics only).

Band allocation (the single source of truth for the /24 offsets):

    .1          kubernetes (reserved)
    .10         kube-dns (reserved)
    .21 - .29   meeting-scribe (pyannote .21, tts .22, asr .23, tts-trial .29)
    .30 - .39   autosre (vllm .30, proxy .31, codex .32, browser .33, dropbox .34;
                spare from .35)
    .40 - .55   aidp (see ``_AIDP_PIN_OFFSETS``; spare from .52)

The service-CIDR /24 BASE is box-specific. The GB10 standard config pins
service-cidr 10.96.0.0/12, so its ``kubernetes`` Service is 10.96.0.1 and the
pins live under 10.96.0.x. A DRIFTED box (amd-gaming runs k3s' defaults:
service-cidr 10.43.0.0/16, ``kubernetes`` 10.43.0.1) rebases the SAME offsets
under its own /24 via :func:`detect_pin_base` + :func:`aidp_pins_for_base`, so
one chart and one CLI serve both service CIDRs. The static ``REGISTRY`` below is
the GB10 base (10.96.0); the amd overlay supplies the rebased addresses and the
deploy path preflights them with :func:`validate_pins`.
"""

from __future__ import annotations

from sddc.output import SddcError

# Namespaces.
SCRIBE_NS = "meeting-scribe"
AUTOSRE_NS = "autosre"
AIDP_NS = "aidp"

# The GB10 service-CIDR /24 base (10.96.0.0/12 -> kubernetes 10.96.0.1). Every
# non-gb10 box rebases the aidp band onto its own base via detect_pin_base().
_DEFAULT_PIN_BASE = "10.96.0"

# The aidp pin BAND, as {service: (host-octet-offset, port)}. This offset map is
# the single source of truth for the aidp addresses: both the static REGISTRY
# (base 10.96.0) and the amd rebase (aidp_pins_for_base(detect_pin_base())) derive
# from it, so an aidp address only ever changes here. Offsets .40-.50 are in use;
# .51-.55 are the documented spare (see the module docstring band allocation).
_AIDP_PIN_OFFSETS: dict[str, tuple[int, int]] = {
    "aidp-minio": (40, 9000),
    "aidp-postgres": (41, 5432),
    "aidp-lakekeeper": (42, 8181),
    "aidp-trino": (43, 8080),
    "aidp-elasticsearch": (44, 9200),
    "aidp-milvus": (45, 19530),
    "aidp-argo-server": (46, 2746),
    "aidp-vllm-embed": (47, 8020),
    "aidp-ui": (48, 4322),
    "aidp-mcp-trino": (49, 9095),
    "aidp-mcp-es": (50, 9096),
    "aidp-visual-embed": (51, 8030),
}


def aidp_pins_for_base(base: str = _DEFAULT_PIN_BASE) -> dict[str, tuple[str, int]]:
    """The aidp pin table rebased onto a service-CIDR /24 ``base`` string.

    ``aidp_pins_for_base("10.96.0")`` reproduces the GB10 aidp entries verbatim;
    ``aidp_pins_for_base("10.43.0")`` yields amd-gaming's rebased addresses.
    Returns {service: (clusterIP, port)}.
    """
    return {svc: (f"{base}.{off}", port) for svc, (off, port) in _AIDP_PIN_OFFSETS.items()}


# The full pin table: {(namespace, service): (clusterIP, port)}, at the GB10 base.
# autosre-dropbox is a NodePort-type Service; its ClusterIP is pinned all the
# same (type only changes how it is ALSO exposed, not its in-cluster address).
# The aidp rows are derived from _AIDP_PIN_OFFSETS so the band stays single-source.
REGISTRY: dict[tuple[str, str], tuple[str, int]] = {
    (SCRIBE_NS, "meeting-scribe-pyannote"): ("10.96.0.21", 8001),
    (SCRIBE_NS, "meeting-scribe-tts"): ("10.96.0.22", 8002),
    (SCRIBE_NS, "meeting-scribe-vllm-asr"): ("10.96.0.23", 8003),
    (SCRIBE_NS, "meeting-scribe-tts-trial"): ("10.96.0.29", 8012),
    (AUTOSRE_NS, "autosre-vllm-local"): ("10.96.0.30", 8010),
    (AUTOSRE_NS, "autosre-proxy"): ("10.96.0.31", 8011),
    (AUTOSRE_NS, "autosre-codex-proxy"): ("10.96.0.32", 8012),
    (AUTOSRE_NS, "autosre-browser"): ("10.96.0.33", 3010),
    (AUTOSRE_NS, "autosre-dropbox"): ("10.96.0.34", 8443),
    **{(AIDP_NS, svc): pin for svc, pin in aidp_pins_for_base().items()},
}


def pinned_ip(namespace: str, service: str) -> str:
    """Pinned ClusterIP for a registered Service. KeyError on an unknown pin."""
    return REGISTRY[(namespace, service)][0]


def pinned_port(namespace: str, service: str) -> int:
    """Pinned port for a registered Service. KeyError on an unknown pin."""
    return REGISTRY[(namespace, service)][1]


def pinned_url(namespace: str, service: str, scheme: str = "http") -> str:
    """Base URL (``scheme://ip:port``) for a registered Service."""
    ip, port = REGISTRY[(namespace, service)]
    return f"{scheme}://{ip}:{port}"


def pins_for_namespace(namespace: str) -> dict[str, tuple[str, int]]:
    """All pins in one namespace: {service: (clusterIP, port)}."""
    return {svc: pin for (ns, svc), pin in REGISTRY.items() if ns == namespace}


# ---------------------------------------------------------------------------
# Live-cluster rebasing + pin preflight (amd-gaming's drifted service CIDR)
# ---------------------------------------------------------------------------


def _kubectl_run(args: list[str], timeout: int = 30):
    """Run a kubectl read with the operator kubeconfig; None on tooling failure.

    Lazy-imports the k3s core helpers so this module (imported very widely) never
    pulls the kubectl machinery at import time, which would risk an import cycle.
    """
    import subprocess

    from sddc.commands.k3s._core import _env_for_kubeconfig, _sudo_if_needed

    try:
        return subprocess.run(
            _sudo_if_needed(["kubectl", *args]),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=_env_for_kubeconfig(),
        )
    except OSError, subprocess.SubprocessError:
        return None


def _kubernetes_service_ip() -> str | None:
    """The ``kubernetes`` Service ClusterIP (first address of the service CIDR)."""
    r = _kubectl_run(["get", "svc", "kubernetes", "-n", "default", "-o", "jsonpath={.spec.clusterIP}"])
    if r is None or r.returncode != 0:
        return None
    ip = r.stdout.strip()
    return ip or None


def _slash24_prefix(ip: str) -> str:
    """First three octets of an IPv4 address ("10.43.0.1" -> "10.43.0")."""
    import ipaddress

    return str(ipaddress.ip_network(f"{ip}/24", strict=False).network_address).rsplit(".", 1)[0]


def detect_pin_base(default: str = _DEFAULT_PIN_BASE) -> str:
    """The service-CIDR /24 base the pins live under, read from the live cluster.

    Reads the ``kubernetes`` Service ClusterIP (10.96.0.1 on the GB10 standard
    config, 10.43.0.1 on amd-gaming's drifted default) and returns its /24 prefix
    ("10.96.0", "10.43.0"). Falls back to ``default`` when the cluster is
    unreachable (fresh box, off-box invocation), so a GB10 call site produces the
    identical base it always has.
    """
    ip = _kubernetes_service_ip()
    if not ip:
        return default
    try:
        return _slash24_prefix(ip)
    except ValueError:
        return default


def _service_networks() -> list:
    """The live service CIDR(s) as ipaddress networks.

    Prefers the ServiceCIDR API resource (GA on modern k3s), falling back to the
    /24 around the ``kubernetes`` Service (a strict subset of the real CIDR, which
    is sufficient because the pin bands are single-/24).
    """
    import ipaddress

    nets: list = []
    r = _kubectl_run(["get", "servicecidr", "-o", "jsonpath={range .items[*]}{.spec.cidrs[*]}{' '}{end}"])
    if r is not None and r.returncode == 0 and r.stdout.strip():
        for tok in r.stdout.split():
            try:
                nets.append(ipaddress.ip_network(tok, strict=False))
            except ValueError:
                continue
    if nets:
        return nets
    base = detect_pin_base()
    return [ipaddress.ip_network(f"{base}.0/24", strict=False)]


def _live_service_ip_holders() -> dict[str, tuple[str, str]]:
    """{clusterIP: (namespace, service)} across every live Service."""
    import json

    holders: dict[str, tuple[str, str]] = {}
    r = _kubectl_run(["get", "svc", "-A", "-o", "json"])
    if r is None or r.returncode != 0:
        return holders
    try:
        items = json.loads(r.stdout).get("items", [])
    except ValueError, TypeError:
        return holders
    for it in items:
        ns = it.get("metadata", {}).get("namespace", "")
        name = it.get("metadata", {}).get("name", "")
        ip = it.get("spec", {}).get("clusterIP", "")
        if ip and ip != "None":
            holders[ip] = (ns, name)
    return holders


def validate_pins(namespace: str, pins: dict[str, tuple[str, int]]) -> None:
    """Preflight requested ClusterIP pins against live cluster reality.

    Every pin must (1) fall inside a live service CIDR and (2) be free, or already
    held by the same-named Service in ``namespace`` (an idempotent redeploy
    re-pins its own address). A pin outside the service CIDR, or already taken by
    a DIFFERENT Service, raises :class:`SddcError` BEFORE any helm mutation, so a
    collision surfaces as a clear preflight error instead of a half-applied
    release. No-op for an empty ``pins`` map.
    """
    import ipaddress

    if not pins:
        return
    nets = _service_networks()
    holders = _live_service_ip_holders()
    problems: list[str] = []
    for svc, (ip, _port) in sorted(pins.items()):
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            problems.append(f"{namespace}/{svc}: pin {ip!r} is not a valid IP address")
            continue
        if nets and not any(addr in n for n in nets):
            cidrs = ", ".join(str(n) for n in nets)
            problems.append(f"{namespace}/{svc}: pin {ip} is outside the live service CIDR(s) {cidrs}")
            continue
        holder = holders.get(ip)
        if holder is not None and holder != (namespace, svc):
            problems.append(f"{namespace}/{svc}: pin {ip} already allocated to {holder[0]}/{holder[1]}")
    if problems:
        raise SddcError("ClusterIP pin preflight failed (resolve before deploy):\n  " + "\n  ".join(problems))


# URL helper constants (the form host callers actually dial).
SCRIBE_DIARIZE_URL = pinned_url(SCRIBE_NS, "meeting-scribe-pyannote")
SCRIBE_TTS_URL = pinned_url(SCRIBE_NS, "meeting-scribe-tts")
SCRIBE_ASR_URL = pinned_url(SCRIBE_NS, "meeting-scribe-vllm-asr")
SCRIBE_TTS_TRIAL_URL = pinned_url(SCRIBE_NS, "meeting-scribe-tts-trial")
AUTOSRE_VLLM_URL = pinned_url(AUTOSRE_NS, "autosre-vllm-local")
AUTOSRE_PROXY_URL = pinned_url(AUTOSRE_NS, "autosre-proxy")
AUTOSRE_CODEX_PROXY_URL = pinned_url(AUTOSRE_NS, "autosre-codex-proxy")
AUTOSRE_BROWSER_URL = pinned_url(AUTOSRE_NS, "autosre-browser")
AUTOSRE_DROPBOX_URL = pinned_url(AUTOSRE_NS, "autosre-dropbox", scheme="https")
AIDP_MINIO_URL = pinned_url(AIDP_NS, "aidp-minio")
AIDP_LAKEKEEPER_URL = pinned_url(AIDP_NS, "aidp-lakekeeper")
AIDP_TRINO_URL = pinned_url(AIDP_NS, "aidp-trino")
AIDP_ES_URL = pinned_url(AIDP_NS, "aidp-elasticsearch")
AIDP_MILVUS_URL = pinned_url(AIDP_NS, "aidp-milvus")
AIDP_ARGO_URL = pinned_url(AIDP_NS, "aidp-argo-server")
AIDP_EMBED_URL = pinned_url(AIDP_NS, "aidp-vllm-embed")
AIDP_UI_URL = pinned_url(AIDP_NS, "aidp-ui")
AIDP_MCP_TRINO_URL = pinned_url(AIDP_NS, "aidp-mcp-trino")
AIDP_MCP_ES_URL = pinned_url(AIDP_NS, "aidp-mcp-es")
