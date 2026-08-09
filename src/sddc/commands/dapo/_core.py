"""sddc dapo - shared constants + pure/impure helpers (no Click).

Split out of the original single-file ``sddc.commands.dapo`` module so
no file exceeds the 1000-line hard limit. Behaviour is unchanged: this
module holds the constants, the hermetic pure helpers (unit-tested
without network / a real bundle), and the small impure helpers shared
across the phase command modules. The Click group/commands live in
``_group`` and the phase modules.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import click

from sddc.creds import get_credential
from sddc.output import SddcError
from sddc.tools.incus import incus_cmd
from sddc.tools.steps import _run_step, _sddc_bin  # noqa: F401  (re-exported)

# Bundle handling (sha256, Dell signature verify, zip extraction) lives
# in _bundle.py; re-export the public surface so existing imports keep
# working.
from ._bundle import (  # noqa: F401  (re-exported)
    DELL_SIG_DIGEST,
    _outer_entries,
    _unzip_to,
    _zip_member_size,
    parse_checksum_file,
    sha256_file,
    verify_dell_signature,
)
from ._snippets import (  # noqa: F401  (re-exported)
    _dapo_netpol_relax_snippet,
    _iam_db_bypass_snippet,
    _keycloak_boost_snippet,
    _loader_boost_snippet,
    _psa_boost_snippet,
)

# Persisted-artifact root, mirrors the ~/.sddc/dap-tokens.json pattern.
SDDC_DAP_DIR = Path.home() / ".sddc" / "dap"
DEFAULT_BUNDLE = Path.home() / "dap" / "DellAutomationPlatform_v2.0.0.1.zip"

DEFAULT_DAP_CLUSTER = "dap-staging"

_DNSMASQ_DAP_FILE = "/etc/dnsmasq.d/sddc-dap.conf"
_DNSMASQ_EXTERNAL_FILE = "/etc/dnsmasq.d/sddc-external-dns.conf"

# ---------------------------------------------------------------------------
# dap-runner - the amd64 Incus VM that runs Dell's install-upgrade.sh
# ---------------------------------------------------------------------------
#
# VM-ONLY CONTRACT (user-confirmed, no fallback): the runner is an Incus
# VM (KVM). install-upgrade.sh does `docker run --privileged
# --network=host`, which is a known cliff inside an unprivileged Incus
# *container*; a VM has its own kernel so docker behaves like bare metal.
# Every command here asserts the runtime type is "virtual-machine".

RUNNER_NAME = "dap-runner"

# EO image loader cgroup boost. install-upgrade.sh self-checksums (it is
# the first entry in .resources/checksum.txt) so it CANNOT be patched,
# and it starts the loader as `docker run ... -m 2g --cpus=2`. 2 CPU /
# 2 GiB cannot parse+push 126 images / ~20 GB inside the loader's
# readonly IMAGE_LOADER_COMPLETION_WAIT_MAX=2400 s (measured ~0.5 img/min
# → 6 h / 32-of-126). cgroup CPU/mem are live-tunable, so `docker update`
# raises the limits on the *running* loader with no restart (the
# in-flight load/push is preserved). The runner VM is 8 vCPU / 16 GiB so
# 8 CPU / 12 GiB is available.
LOADER_CONTAINER = "eo-images-loader"
LOADER_BOOST_CPUS = 8
LOADER_BOOST_MEM_GIB = 12

# DAP's Keycloak (the dsp-iam-login-svc StatefulSet) ships a 500m CPU
# limit. Un-`--optimized` Keycloak does a Quarkus build + realm import
# every boot; throttled to 500m that takes ~350s, but the pod's
# startupProbe budget is only 315s (15s + 60*5s) → kubelet SIGTERMs it
# the instant it finishes booting → infinite restart loop → never
# Ready → `helm --install --wait dap-portal` times out and the whole
# portal install fails. 4 CPU boots Keycloak in ~150s (proven), well
# inside the probe budget. The chart is vendor/checksum-locked, so we
# raise it live (mirrors the EO loader-boost approach).
KEYCLOAK_STS = "dsp-iam-login-svc"
KEYCLOAK_NS = "dapp"
KEYCLOAK_BOOST_CPU = "4"
KEYCLOAK_BOOST_CPU_REQ = "1"
# More CPU alone isn't enough: even at 4 CPU Keycloak's Quarkus build +
# realm import legitimately takes ~330s under full-install load, still
# over the chart's 315s startupProbe budget (15s + 60*5s) → SIGTERM
# restart-loop. The deterministic fix is relaxing the probe, not
# chasing a load-dependent CPU number. 180 → 15s + 180*5s = 915s.
KEYCLOAK_STARTUP_FAILURE_THRESHOLD = 180

# Keycloak hostname pinning (fixes dell.com post-login redirect).
#
# Without `KC_HOSTNAME` set Keycloak builds `iss` claims from each
# request's URL. Browser hits `https://dap-portal.sddc.info/auth/...`
# and gets a code stamped with that issuer. Then `dsp-iam-session-svc`
# exchanges the code in-cluster via `http://dsp-iam-login-svc-http/...`
# - Keycloak interprets that as a different issuer and rejects with
# `invalid_grant: Code not valid`. session-svc treats any callback
# error by hard-redirecting to `https://www.dell.com/en-us/lp/contact-us`
# (the message Brad kept landing on). Forcing KC_HOSTNAME makes
# Keycloak emit the public issuer on every request - backchannel and
# frontchannel both - so the exchange matches and the user lands on
# `/home`. Proven live 2026-05-18.
#
# We pin replicas=1 in the same pass: the chart deploys two Keycloak
# replicas but the lab portal-nginx round-robins between them without
# sticky sessions, so the auth code is created on one pod and exchanged
# against the other → `expired_code`. Single replica eliminates the
# split. Keycloak still has full HA-ready config; this is a lab cap.
KEYCLOAK_HOSTNAME_URL = "https://dap-portal.sddc.info/auth"
KEYCLOAK_REPLICAS = 1

# Keycloak↔Postgres deadlock on the DAP IAM service mesh.
#
# DAP's `hzp-iam-proxy` sidecar is an L7/HTTP mTLS proxy. The injected
# `hzp-iam-proxy-init` installs an Istio-style iptables REDIRECT
# (ISTIO_SERVICE_CIDR=*) that captures ALL of the pod's outbound TCP and
# funnels it through that HTTP proxy. Every other dapp component only
# speaks HTTP through it, so it works. Keycloak is the sole component
# that must open a *raw PostgreSQL wire-protocol* connection outbound
# (to `postgresql-pgpool:5432`) - the HTTP proxy cannot tunnel the
# non-HTTP postgres protocol, mangles the handshake and resets it, so
# Keycloak dies with `EOFException` (at enableSSL, then doAuthentication)
# in a deterministic crash-loop. Keycloak is IAM-core, so this also
# wedges `keycloak-mngmnt-job` and the whole IAM tier → portal install
# hangs. Proven: a *direct* (un-redirected) psql with Keycloak's own
# creds to pgpool succeeds - the DB/creds are fine, only the proxy path
# is broken.
#
# Two-part deterministic fix, both required:
# 1. pgpool ships `ssl = off`; the PG JDBC driver still probes SSL
# first (`enableSSL`) unless told not to → set Keycloak's datasource
# `KC_DB_URL_PROPERTIES=?sslmode=disable` so it connects plaintext.
# 2. Exclude the cluster pod+service CIDRs from the proxy's outbound
# redirect via the injector spec's `EXCLUDE_OUTBOUND_CIDR_LIST` (it
# maps to the init's `ISTIO_SERVICE_EXCLUDE_CIDR`, symmetric to the
# already-honored `EXCLUDE_INBOUND_PORTS_LIST=15022`). The redirect
# matches on POST-DNAT pod IPs, so excluding the pgpool *ClusterIP*
# /32 never matches - it must be the pod/service CIDRs. The webhook
# caches the spec at its own start, so the ConfigMap edit only
# takes effect after the webhook is restarted AND Keycloak is
# re-injected (pod recycled). With the DB bypassing the mesh the
# connection is direct+plaintext - exactly the proven-good path.
IAM_INJECT_CM = "iam-injection-specs"
IAM_WEBHOOK_DEPLOY = "hzp-iam-webhook"
KEYCLOAK_DB_URL_PROPS = "?sslmode=disable"


# ---------------------------------------------------------------------------
# Pure helpers (hermetic - unit-tested without network / a real bundle)
# ---------------------------------------------------------------------------


def _ensure_private_dir(path: Path) -> Path:
    """mkdir -p with mode 0700 (idempotent); tighten if it already exists."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _linstor_ctl(args: list[str], container: str, timeout: int = 60):
    """Run linstor *inside the controller container* via incus exec.

    The bare `linstor` CLI on the mgmt host defaults to
    localhost:3370, but the controller runs in the
    ``linstor-controller`` Incus container - so we mirror exactly what
    `sddc linstor` does (sddc.commands.linstor._controller_exec) rather
    than reinvent controller resolution.
    """
    return incus_cmd(["exec", container, "--", "linstor", *args], timeout=timeout)


def _linstor_ctl_json(args: list[str], container: str, timeout: int = 60):
    """`linstor -m <args>` inside the controller container → parsed JSON."""
    ok, stdout, stderr = _linstor_ctl(["-m", *args], container, timeout=timeout)
    if ok and stdout.strip():
        try:
            return True, json.loads(stdout), stderr
        except json.JSONDecodeError as e:
            return False, None, f"invalid JSON from linstor: {e}"
    return False, None, stderr


# ---------------------------------------------------------------------------
# Phase 2 - codified parallel-cluster build orchestration
# ---------------------------------------------------------------------------


# _run_step / _sddc_bin now live in sddc.tools.steps (shared with the
# monitoring orchestrator); imported above and re-exported unchanged.


# ---------------------------------------------------------------------------
# Phase 3 - cluster prereqs (cert-manager + Istio + registry + DNS)
# ---------------------------------------------------------------------------


def _write_dnsmasq_records(records: dict[str, str]) -> bool:
    """Write A-records to mgmt's dnsmasq + RESTART when they change.

    Lab DNS is dnsmasq on the mgmt host (10.10.1.1), NOT MikroTik.
    Mirrors talos.py's sudo-tee pattern. Returns True on success.

    NOTE: `systemctl reload dnsmasq` (SIGHUP) does NOT re-read
    ``address=`` entries from /etc/dnsmasq.d/* in the lab's dnsmasq -
    it returns 0 while continuing to serve the OLD in-memory records.
    A reload-with-restart-only-on-failure therefore silently strands
    stale DNS (observed live: dap-portal kept resolving to the old
    istio-ingress IP → portal 502 / token-fetch failure long after the
    file said the HAProxy IP). So: only act when the file content
    actually changes, and when it does, **restart** (same lesson as
    _ensure_dnsmasq_external_listen). Idempotent: unchanged file →
    no write, no restart.
    """
    body = "# Generated by sddc dapo - do not edit by hand.\n"
    for host, ip in sorted(records.items()):
        body += f"address=/{host}/{ip}\n"

    try:
        existing = Path(_DNSMASQ_DAP_FILE).read_text()
    except FileNotFoundError, PermissionError, OSError:
        existing = None
    if existing == body:
        return True  # records already current - no restart (idempotent)

    try:
        Path(_DNSMASQ_DAP_FILE).write_text(body)
    except PermissionError, OSError:
        rc = subprocess.run(
            ["sudo", "-n", "tee", _DNSMASQ_DAP_FILE],
            input=body,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if rc.returncode != 0:
            click.echo(f"  WARNING: cannot write {_DNSMASQ_DAP_FILE} ({rc.stderr.strip()}); records:")
            click.echo(body)
            return False
    # reload is insufficient for address= changes - restart.
    rc = subprocess.run(
        ["sudo", "-n", "systemctl", "restart", "dnsmasq"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if rc.returncode != 0:
        click.echo(f"  WARNING: dnsmasq restart failed ({rc.stderr.strip()[:160]})")
    return rc.returncode == 0


def _ensure_dnsmasq_external_listen(address: str, interface: str) -> bool:
    """Make mgmt's dnsmasq also answer *.sddc.info on an external IP.

    The lab dnsmasq is bound (bind-interfaces) only to 10.10.1.1/br-prov,
    so an upstream resolver (e.g. a UniFi gateway conditional-forwarding
    *.sddc.info) pointed at mgmt's office-LAN IP gets nothing. This adds
    a managed drop-in with ``listen-address=<address>`` plus
    ``no-dhcp-interface=<interface>`` so mgmt never DHCP-serves the
    office LAN. Idempotent: only rewrites + restarts dnsmasq when the
    desired content changes (a new listen-address needs a *restart*, not
    a reload - dnsmasq binds its sockets at startup). Returns True iff it
    changed something.
    """
    body = (
        "# Generated by sddc dapo - do not edit by hand.\n"
        f"# Expose lab *.sddc.info DNS to clients via {address} ({interface}).\n"
        "# DNS only - no DHCP on this NIC.\n"
        f"listen-address={address}\n"
        f"no-dhcp-interface={interface}\n"
    )
    try:
        current = Path(_DNSMASQ_EXTERNAL_FILE).read_text()
    except FileNotFoundError, OSError:
        current = ""
    if current == body:
        return False
    try:
        Path(_DNSMASQ_EXTERNAL_FILE).write_text(body)
    except PermissionError, OSError:
        rc = subprocess.run(
            ["sudo", "-n", "tee", _DNSMASQ_EXTERNAL_FILE],
            input=body,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if rc.returncode != 0:
            click.echo(f"  WARNING: cannot write {_DNSMASQ_EXTERNAL_FILE} ({rc.stderr.strip()})")
            return False
    rc = subprocess.run(
        ["sudo", "-n", "systemctl", "restart", "dnsmasq"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if rc.returncode != 0:
        click.echo(f"  WARNING: dnsmasq restart failed ({rc.stderr.strip()[:160]})")
        return False
    click.echo(f"  dnsmasq now also answers on {address}:53 ({interface}) for *.sddc.info")
    return True


def _runner_type() -> str | None:
    """Incus instance type of dap-runner: 'virtual-machine', 'container', or None."""
    ok, stdout, _ = incus_cmd(["list", RUNNER_NAME, "--format", "json"], timeout=15)
    if not ok:
        return None
    try:
        items = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if not items:
        return None
    return items[0].get("type")


def _runner_status_dict() -> dict:
    ok, stdout, _ = incus_cmd(["list", RUNNER_NAME, "--format", "json"], timeout=15)
    if not ok or not stdout.strip():
        return {}
    try:
        items = json.loads(stdout)
    except json.JSONDecodeError:
        return {}
    return items[0] if items else {}


# ---------------------------------------------------------------------------
# Phase 4 - DAP install (runs inside the dap-runner VM) + Phase 6 verify
# ---------------------------------------------------------------------------


def _scrub(text: str, secrets: list[str]) -> str:
    """Redact secret values from text before it is persisted/echoed."""
    out = text
    for s in secrets:
        if s:
            out = out.replace(s, "***REDACTED***")
    return out


def _runner_exec(script: str, exec_timeout: int = 600):
    """bash -lc <script> inside the dap-runner VM."""
    return incus_cmd(["exec", RUNNER_NAME, "--", "bash", "-lc", script], timeout=exec_timeout)


def _clear_pending_helm_locks(
    kube: str,
    # The chart-managed Helm release names (NOT the FQDN-style "dap-orchestrator").
    # install-upgrade.sh installs `native-edge-orchestrator` into dapo, so a
    # SIGKILL'd prior orchestrator run leaves THAT release in `pending-install`,
    # and `helm ls --pending` re-fires error 0x01601000C ("Another script that
    # is installing orchestrator … already running") even though nothing is.
    # Using the wrong name here is exactly why the lock kept reappearing.
    releases=(("dap-portal", "dapp"), ("native-edge-orchestrator", "dapo")),
) -> list[str]:
    """Delete Helm release Secrets stuck in ``pending-*`` for the DAP releases.

    install-upgrade.sh's parallel-install guard (error 0x01601000C) is
    just ``helm ls --pending`` returning non-empty. A SIGKILL'd prior
    run (kill-relaunch on the in-place path) leaves the release in
    ``pending-upgrade``; ``helm rollback`` can't fix it (this chart's
    db-init Jobs are immutable → rollback errors), so the only safe
    unstick is to delete the aborted revision's
    ``sh.helm.release.v1.<rel>.v<n>`` Secret, reverting Helm's view to
    the last good revision (running workloads untouched). Idempotent:
    no pending Secret → no-op. Returns the list of deleted Secrets.
    """
    from sddc.tools.kubectl import kubectl_cmd

    deleted: list[str] = []
    for rel, ns in releases:
        ok, out, _ = kubectl_cmd(
            [
                "-n",
                ns,
                "get",
                "secret",
                "-l",
                f"owner=helm,name={rel}",
                "-o",
                'jsonpath={range .items[*]}{.metadata.labels.status}{" "}{.metadata.name}{"\\n"}{end}',
            ],
            timeout=20,
            kubeconfig=kube,
        )
        if not ok:
            continue
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].startswith("pending"):
                sec = parts[1]
                dok, _, _ = kubectl_cmd(["-n", ns, "delete", "secret", sec], timeout=20, kubeconfig=kube)
                if dok:
                    deleted.append(f"{ns}/{sec}")
    return deleted


# Bitnami stateful charts in the DAP portal bundle (postgresql-repmgr,
# edgevault, nats-jetstream, opensearch) generate their auth material
# into Helm-managed Secrets and persist initialised data on PVCs.
# `uninstall_portal` (install-upgrade.sh's retry path) deletes the Helm
# release + pods but NOT the PVCs (k8s keeps PVCs by default). The next
# `helm --install` regenerates fresh password Secrets, but the OLD PVC
# data still has the OLD passwords baked in → e.g. postgresql-repmgr's
# `repmgrd` gets `FATAL: password authentication failed for user
# "repmgr"`, postgres crash-loops, every db-init Job hangs, Keycloak +
# the whole IAM tier never come up. Each value is (pvc-name-prefix,
# pod-name-prefix) for the chart's StatefulSet.
PORTAL_STATEFUL = (
    ("data-postgresql-postgresql-", "postgresql-postgresql-"),
    ("data-edgevault-", "edgevault-"),
    ("datadir-nats-jetstream-", "nats-jetstream-"),
    ("opensearch-data-dsp-portal-opensearch-", "dsp-portal-opensearch-"),
)


def _ensure_registry_pull_secret(
    kube: str,
    ns: str,
    server: str,
    username: str,
    password: str,
    name: str = "docker-secret",
) -> None:
    """Idempotently (re)create the ``docker-secret`` registry pull secret.

    DAP workloads reference an ``imagePullSecrets: [docker-secret]`` to
    pull ``registry.sddc.info/...`` images, but install-upgrade.sh does
    NOT create it - an earlier (now checkpoint-skipped) bootstrap phase
    did. So on any run where the namespace was recreated while the
    loader checkpoint is preserved (the fast resume path), the secret is
    gone and EVERY pod in the namespace dies ``ImagePullBackOff /
    FailedToRetrieveImagePullSecret (docker-secret)`` - Keycloak, the
    db-init Jobs, the whole tier. Creating it deterministically here
    (the registry creds are already known to install.py) makes image
    pulls independent of namespace/checkpoint state. delete+create =
    idempotent upsert (kubectl has no native secret upsert); the secret
    content is fully derived from the registry creds so recreating it
    is always safe.
    """
    from sddc.tools.kubectl import kubectl_cmd

    kubectl_cmd(
        ["-n", ns, "delete", "secret", name, "--ignore-not-found"],
        timeout=20,
        kubeconfig=kube,
    )
    kubectl_cmd(
        [
            "-n",
            ns,
            "create",
            "secret",
            "docker-registry",
            name,
            f"--docker-server={server}",
            f"--docker-username={username}",
            f"--docker-password={password}",
        ],
        timeout=20,
        kubeconfig=kube,
    )


def _ensure_keycloak_hostname_pinned(
    kube: str,
    sts: str = KEYCLOAK_STS,
    ns: str = KEYCLOAK_NS,
    hostname_url: str = KEYCLOAK_HOSTNAME_URL,
    replicas: int = KEYCLOAK_REPLICAS,
) -> str:
    """Idempotently pin Keycloak's frontend hostname + scale to 1 replica.

    See the ``KEYCLOAK_HOSTNAME_URL`` block comment for the root cause.
    Returns a short status string; raises only on hard kubectl errors.
    Safe to call even when the STS doesn't exist yet (the install starts
    the StatefulSet later; we'll be a no-op until it does).
    """
    from sddc.tools.kubectl import kubectl_cmd

    ok_get, _, _ = kubectl_cmd(["-n", ns, "get", "statefulset", sts, "-o", "name"], timeout=15, kubeconfig=kube)
    if not ok_get:
        return "skip (sts absent)"
    # 1. KC_HOSTNAME - set via `kubectl set env` to merge cleanly into
    # the existing keycloak container env array.
    kubectl_cmd(
        [
            "-n",
            ns,
            "set",
            "env",
            f"statefulset/{sts}",
            "-c",
            "keycloak",
            f"KC_HOSTNAME={hostname_url}",
            "KC_HOSTNAME_BACKCHANNEL_DYNAMIC=false",
        ],
        timeout=20,
        kubeconfig=kube,
    )
    # 2. Scale to a single replica - cross-pod session split causes
    # `expired_code` on the OAuth callback because portal-nginx
    # round-robins between the two Keycloak pods.
    kubectl_cmd(
        ["-n", ns, "scale", "statefulset", sts, f"--replicas={replicas}"],
        timeout=15,
        kubeconfig=kube,
    )
    return f"KC_HOSTNAME={hostname_url} replicas={replicas}"


def _label_dap_namespace_for_webhook_inject(kube: str, namespaces=("dapp", "dapo")) -> list[str]:
    """Label DAP namespaces with ``hzp.iam.webhook/active=true``.

    Both webhook MutatingWebhookConfigurations
    (``dapp-hzp-iam-sidecar-injector`` + ``hzp-iam-sidecar-injector``)
    use a namespaceSelector that requires both ``hzp.iam.webhook/
    active=true`` AND ``kubernetes.io/metadata.name=<ns>``. The chart
    creates the second condition but never the first, so the dapo
    sidecar-injector silently never fires for NEO workloads and they
    boot without their proxy → SERVICE_BOOTSTRAP never runs → no
    client-credentials secrets → portal can't talk to the orchestrator.
    Same issue would hit dapp on a chart-recreated namespace. Label
    both. Idempotent (no-op when already set).
    """
    from sddc.tools.kubectl import kubectl_cmd

    labeled: list[str] = []
    for n in namespaces:
        ok, _, _ = kubectl_cmd(
            [
                "label",
                "ns",
                n,
                "hzp.iam.webhook/active=true",
                "--overwrite",
            ],
            timeout=15,
            kubeconfig=kube,
        )
        if ok:
            labeled.append(n)
    return labeled


def _restart_dapo_nats(kube: str, ns: str = "dapo", sts: str = "nats-jetstream") -> bool:
    """Restart dapo NATS so it reloads its ``accounts`` config.

    DAP renders `nats-jetstream` with `accounts.SYS.users[sys/<pw>]` +
    `no_auth_user: app`. The JetStream StatefulSet that comes up at
    chart-apply time sometimes serves the OLD anonymous-only config in
    memory until restarted; in that state every NEO service that
    connects with `nats://sys:<pw>@...` (the SYS messaging client) gets
    `Authorization Violation` and crashes. The cure is a single STS
    rollout-restart after the chart has stabilised - once the new pods
    come up they load the rendered ``accounts`` block and SYS auth
    succeeds. Idempotent.
    """
    from sddc.tools.kubectl import kubectl_cmd

    ok, _, _ = kubectl_cmd(["-n", ns, "rollout", "restart", "statefulset", sts], timeout=30, kubeconfig=kube)
    return ok


def _configure_org_realm(
    kube: str,
    realm_id: str,
    ns: str = KEYCLOAK_NS,
    pod: str = "dsp-iam-login-svc-0",
    frontend_url: str = KEYCLOAK_HOSTNAME_URL,
) -> bool:
    """Set the org realm's frontendUrl + disable brute-force protection.

    Without `attributes.frontendUrl` the realm advertises whatever
    issuer the request was made through (mirror of KC_HOSTNAME but at
    realm level - protective belt + braces). Brute-force protection
    locks the bootstrap admin on a couple of failed entry attempts; we
    disable it since the install/test flow legitimately retries
    auth as it converges. Both changes are pushed via ``kcadm.sh``
    inside the Keycloak pod using the master admin credentials in
    `secret/keycloak-secret:keycloak-password`. Idempotent.
    """
    from sddc.tools.kubectl import kubectl_cmd

    ok_pw, kp_b64, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "secret",
            "keycloak-secret",
            "-o",
            "jsonpath={.data.keycloak-password}",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok_pw or not kp_b64.strip():
        return False
    import base64
    import shlex

    kp = base64.b64decode(kp_b64).decode()
    base = "/opt/keycloak/bin/kcadm.sh"
    server = "http://localhost:8080/auth"
    # Authenticate kcadm session, set attributes.frontendUrl, disable BFP.
    # shlex.quote the password: it is interpolated into the pod's `sh -c`
    # script, and a single quote in the generated secret would break out of
    # a hand-rolled '...' wrapping.
    script = (
        f"{base} config credentials --server {server} --realm master "
        f"--user keycloak --password {shlex.quote(kp)} >/dev/null 2>&1 && "
        f"{base} update realms/{realm_id} "
        f"-s 'attributes.frontendUrl=\"{frontend_url}\"' "
        f"-s bruteForceProtected=false >/dev/null 2>&1 && echo OK"
    )
    ok, out, _ = kubectl_cmd(
        ["-n", ns, "exec", pod, "-c", "keycloak", "--", "sh", "-c", script],
        timeout=30,
        kubeconfig=kube,
    )
    return ok and "OK" in out


def _ensure_dapo_webhook_cert_valid(kube: str) -> str:
    """Detect + repair the dapo iam-webhook TLS trust chain.

    The DAP chart ships ``secret/hzp-iam-webhook -n dapo`` with a
    serving cert whose `ca.crt` field is the LEAF cert (CA:FALSE, no
    `keyCertSign`). The MutatingWebhookConfiguration's `caBundle` is
    set to that leaf too, so the Kubernetes API server's x509 verifier
    refuses with ``parent certificate cannot sign this kind of
    certificate`` and the dapo sidecar-injector NEVER fires. Pods are
    admitted without proxies → no SERVICE_BOOTSTRAP → no client/NATS
    credentials → orchestrator install hangs `helm --install --wait`
    forever waiting on hzp-ece-firmwareupdate-svc. Identical bug
    pattern across DAP 2.0.0.0 installs on this lab.

    Fix: generate a proper self-signed CA (CA:TRUE,
    KeyCertSign) + a leaf with the correct SANs for the dapo webhook
    Service, replace the secret, patch the MWC `caBundle` to the new
    CA, restart the webhook Deployment. Detects "already fixed" via a
    `dap-fixed=true` annotation on the secret and no-ops in that case.
    Requires an external `scripts/dap_regen_dapo_webhook_cert.sh` -
    same logic, kept as a single script so it can also be run by hand
    against a stuck install. Returns a status string.
    """
    from sddc.tools.kubectl import kubectl_cmd

    ok_sec, _, _ = kubectl_cmd(
        ["-n", "dapo", "get", "secret", "hzp-iam-webhook", "-o", "name"],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok_sec:
        return "skip (secret absent yet)"
    ok_ann, ann, _ = kubectl_cmd(
        [
            "-n",
            "dapo",
            "get",
            "secret",
            "hzp-iam-webhook",
            "-o",
            "jsonpath={.metadata.annotations.dap-fixed}",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if ok_ann and ann.strip() == "true":
        return "already fixed (annotation present)"
    import subprocess

    script = Path(__file__).resolve().parents[3].parent / "scripts" / "dap_regen_dapo_webhook_cert.sh"
    if not script.exists():
        return f"skip (script missing at {script})"
    proc = subprocess.run(
        ["bash", str(script)],
        env={**os.environ, "KUBECONFIG": kube},
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        return f"FAILED rc={proc.returncode}: {proc.stderr.strip()[:200]}"
    kubectl_cmd(
        [
            "-n",
            "dapo",
            "annotate",
            "secret",
            "hzp-iam-webhook",
            "dap-fixed=true",
            "--overwrite",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    return "regenerated CA + leaf, restarted webhook"


def _portal_release_deployed(kube: str, ns: str = "dapp") -> bool:
    """True iff the ``dap-portal`` Helm release is currently ``deployed``.

    A ``deployed`` release == a genuine in-place resume of a live
    portal: its PVCs match its (still-present) Secrets, so they MUST be
    kept. Any other state (absent / ``failed`` / ``uninstalled`` /
    ``pending-*``) means the next install regenerates Secrets, so
    pre-existing PVCs are stale and must be wiped.
    """
    from sddc.tools.kubectl import kubectl_cmd

    ok, out, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "secret",
            "-l",
            "owner=helm,name=dap-portal",
            "-o",
            'jsonpath={range .items[*]}{.metadata.labels.status}{"\\n"}{end}',
        ],
        timeout=20,
        kubeconfig=kube,
    )
    if not ok:
        return False
    return any(line.strip() == "deployed" for line in out.splitlines())


def _wipe_orphaned_portal_pvcs(kube: str, ns: str = "dapp") -> list[str]:
    """Delete stale bitnami stateful PVCs left by a prior uninstalled run.

    See the ``PORTAL_STATEFUL`` block comment for the failure mode
    (stale-PVC password mismatch → postgres crash-loop → IAM deadlock).
    Skipped when the portal release is ``deployed`` (true in-place
    resume - PVCs are valid and hold the only copy of bootstrap state).
    Otherwise every matching PVC is deleted and its StatefulSet pod
    force-deleted so the chart re-provisions a fresh volume that
    initialises against the freshly-generated Secrets. No real customer
    data is ever at risk here: these PVCs only hold install-time
    bootstrap state that does not survive a failed run anyway.
    Idempotent: nothing matching → no-op. Returns wiped PVC names.
    """
    from sddc.tools.kubectl import kubectl_cmd

    if _portal_release_deployed(kube, ns):
        return []

    ok, out, _ = kubectl_cmd(
        ["-n", ns, "get", "pvc", "-o", 'jsonpath={range .items[*]}{.metadata.name}{"\\n"}{end}'],
        timeout=20,
        kubeconfig=kube,
    )
    if not ok:
        return []
    pvcs = [p.strip() for p in out.splitlines() if p.strip()]
    wiped: list[str] = []
    for pvc_prefix, pod_prefix in PORTAL_STATEFUL:
        matched = [p for p in pvcs if p.startswith(pvc_prefix)]
        for pvc in matched:
            dok, _, _ = kubectl_cmd(
                ["-n", ns, "delete", "pvc", pvc, "--ignore-not-found", "--wait=false"],
                timeout=30,
                kubeconfig=kube,
            )
            if dok:
                wiped.append(pvc)
            # Pod name == PVC name with the volumeClaimTemplate prefix
            # swapped for the StatefulSet pod prefix (…-<ordinal>).
            pod = pod_prefix + pvc[len(pvc_prefix) :]
            kubectl_cmd(
                ["-n", ns, "delete", "pod", pod, "--ignore-not-found", "--grace-period=0", "--force"],
                timeout=30,
                kubeconfig=kube,
            )
    return wiped


def _runner_has_loader_image() -> bool:
    """True if the EO image-loader image is present in the runner's docker.

    Decides whether install-upgrade.sh can safely RESUME past the long
    loader/portal phases (its in-cluster checkpoint is honoured) versus
    needing a from-scratch run. The original concern was a *recreated*
    runner (empty docker): resuming past the loader then `docker run`s
    an absent ``hzp/eo-images-loader`` image. If that image IS present
    (runner persisted across a re-run), preserving the checkpoint turns
    a ~1-2 h full re-run into a minutes-long resume.
    """
    ok, out, _ = _runner_exec(
        "docker images --format '{{.Repository}}' 2>/dev/null "
        "| grep -q eo-images-loader && echo present || echo absent",
        exec_timeout=20,
    )
    return bool(ok) and "present" in out


def _loader_inspect() -> tuple[bool, int, int, str]:
    """(exists, nanocpus, memory_bytes, state) of the EO loader container.

    Reads HostConfig.NanoCpus / HostConfig.Memory (the cgroup limits a
    `docker update` mutates) rather than live usage, so the boost
    decision is against the *limit*, idempotently.
    """
    ok, out, _ = _runner_exec(
        f'docker inspect -f "{{{{.HostConfig.NanoCpus}}}} {{{{.HostConfig.Memory}}}} {{{{.State.Status}}}}" '
        f"{LOADER_CONTAINER} 2>/dev/null",
        exec_timeout=20,
    )
    parts = out.strip().split()
    if not ok or len(parts) != 3:
        return False, 0, 0, ""
    try:
        return True, int(parts[0]), int(parts[1]), parts[2]
    except ValueError:
        return False, 0, 0, ""


def _boost_loader_now(cpus: int = LOADER_BOOST_CPUS, mem_gib: int = LOADER_BOOST_MEM_GIB) -> tuple[bool, str]:
    """Idempotently raise the running EO loader's CPU/mem cgroup limits.

    Returns (changed, detail). No-op (changed=False) when the container
    is absent or already at/above target - safe to call anytime, any
    number of times, including against a healthy or already-finished
    install. `docker update` mutates a *running* container's cgroup in
    place, so the in-flight image load/push is preserved (no restart).
    """
    exists, ncpu, mem, state = _loader_inspect()
    if not exists:
        return False, f"{LOADER_CONTAINER} not present (nothing to boost)"
    target_ncpu = cpus * 1_000_000_000
    target_mem = mem_gib * 1024 * 1024 * 1024
    if ncpu >= target_ncpu and mem >= target_mem:
        return False, f"already boosted ({ncpu / 1e9:.0f} CPU / {mem // 1024**3} GiB, state={state})"
    ok, _, err = _runner_exec(
        f"docker update --cpus {cpus} --memory {mem_gib}g --memory-swap {mem_gib}g {LOADER_CONTAINER}",
        exec_timeout=30,
    )
    if not ok:
        return False, f"docker update failed: {err.strip()[:200]}"
    _, ncpu2, mem2, state2 = _loader_inspect()
    return True, (
        f"{ncpu / 1e9:.0f} CPU / {mem // 1024**3} GiB -> {ncpu2 / 1e9:.0f} CPU / {mem2 // 1024**3} GiB (state={state2})"
    )


def _write_runner_hosts(records: dict[str, str]) -> None:
    """Pin the DAP hostnames in the runner's /etc/hosts.

    The runner's DHCP resolver doesn't query mgmt's dnsmasq for the
    lab-local *.sddc.info records (only public DNS works there), so
    install-upgrade.sh's `docker push registry.sddc.info/...` can't
    resolve. A managed /etc/hosts block is deterministic and
    independent of DHCP DNS propagation. Idempotent (block replaced).
    """
    if not records:
        return
    lines = ["echo '# >>> sddc dapo >>>'"]
    for host, ip in sorted(records.items()):
        lines.append(f"echo '{ip} {host}'")
    lines.append("echo '# <<< sddc dapo <<<'")
    body = "; ".join(lines)
    script = f"sed -i '/# >>> sddc dapo >>>/,/# <<< sddc dapo <<</d' /etc/hosts; {{ {body}; }} >> /etc/hosts"
    ok, _, stderr = _runner_exec(script, exec_timeout=30)
    if not ok:
        raise SddcError(f"Failed to pin DAP hosts in runner /etc/hosts: {stderr.strip()[:200]}")
    click.echo(f"  runner /etc/hosts: {len(records)} DAP record(s) pinned")


def _phase3c_canary(registry_url: str, user: str, pw: str) -> None:
    """Phase-3c gate: prove the runner→registry path end-to-end.

    Validates exactly what install-upgrade.sh's image push needs: DNS
    resolution of registry.sddc.info, the sddc-dap CA being trusted
    (curl + docker TLS), htpasswd auth, and a real push round-trip - via
    a plain busybox image. The Dell loader image lives INSIDE the 20 GB
    bundle and is `docker load`-ed by install-upgrade.sh itself, so the
    canary must NOT try to `docker run` it (it isn't pullable).
    Asserts PHASE-3C-CANARY-PASS.
    """
    click.echo("=== Phase-3c canary (runner -> live registry) ===")
    script = (
        f"set -euo pipefail; "
        f"R={registry_url}; U={user}; P={pw!r}; "
        'curl -fsSL -u "$U:$P" "https://$R/v2/" | head -c 80; echo; '
        'echo "$P" | docker login "$R" -u "$U" --password-stdin; '
        "TAG=phase3c-$(date +%s); "
        "docker pull busybox:1.37.0; "
        'docker tag busybox:1.37.0 "$R/lab/canary:$TAG"; '
        'docker push "$R/lab/canary:$TAG"; '
        "echo PHASE-3C-CANARY-PASS"
    )
    ok, stdout, stderr = _runner_exec(script, exec_timeout=900)
    blob = stdout + stderr
    for neg in (
        "Cannot connect to the Docker daemon",
        "unauthorized",
        "x509: certificate signed by unknown authority",
        "manifest unknown",
        "connection refused",
        "i/o timeout",
    ):
        if neg in blob:
            raise SddcError(f"Phase-3c canary FAILED - saw {neg!r}")
    if "PHASE-3C-CANARY-PASS" not in blob:
        raise SddcError(f"Phase-3c canary did not pass: {_scrub(blob, [pw])[-400:]}")
    click.echo("  PHASE-3C-CANARY-PASS")


# ---------------------------------------------------------------------------
# Phase 5 - onboard Supermicro BMCs as Redfish endpoints
# ---------------------------------------------------------------------------


def _bmc_creds_for(host_user, host_pw):
    """Return an ordered list of (user, pw, label) BMC credential
    attempts. admin / DAPO_BMC_PASSWORD is the verified scheme for the
    SDDC Supermicro BMCs (REDFISH_* and the WiFi YUNOMOTOCHO_PSK both
    411'd in testing); try it first, then REDFISH_* as a fallback. All
    from the age store - never hardcoded."""
    attempts = []
    bmc_pw = get_credential("DAPO_BMC_PASSWORD")
    if bmc_pw:
        attempts.append(("admin", bmc_pw, "admin/DAPO_BMC_PASSWORD"))
    if host_user and host_pw:
        attempts.append((host_user, host_pw, "REDFISH_*"))
    return attempts
