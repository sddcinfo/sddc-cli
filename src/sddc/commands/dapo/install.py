"""sddc dapo - Phase 4 install, Phase 6 verify, Phase 5 onboard-supermicro.

Split out of the original single-file ``sddc.commands.dapo`` module.
Behaviour, docstrings and comments are unchanged.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shlex

import click

from sddc.config import dap_host_records, load_cluster_config, load_credentials, load_nodes
from sddc.creds import get_credential
from sddc.output import SddcError
from sddc.tools.incus import incus_cmd
from sddc.tools.kubectl import kubectl_cmd
from sddc.tools.steps import _run_step
from sddc.tools.talosctl import cluster_kubeconfig

from ._chart_fixes import (
    _ensure_dapo_admin_password,
    _ensure_dapo_eula_accepted,
    _ensure_dapo_orchestrator_ingress_class,
    _ensure_dapp_edgevault_service_unsealed_only,
    _ensure_dapp_vault_bootstrap_single_pod,
    _ensure_dsp_iam_login_single_replica,
    _force_complete_opensearch_manage_job,
    _override_dapp_edgevault_vault_readiness,
    _reissue_dapo_imtls_certs,
    _restart_dapp_pgpool_for_service_users,
)
from ._core import (
    DEFAULT_BUNDLE,
    DEFAULT_DAP_CLUSTER,
    RUNNER_NAME,
    SDDC_DAP_DIR,
    _bmc_creds_for,
    _clear_pending_helm_locks,
    _configure_org_realm,
    _dapo_netpol_relax_snippet,
    _ensure_dapo_webhook_cert_valid,
    _ensure_keycloak_hostname_pinned,
    _ensure_private_dir,
    _ensure_registry_pull_secret,
    _iam_db_bypass_snippet,
    _keycloak_boost_snippet,
    _label_dap_namespace_for_webhook_inject,
    _loader_boost_snippet,
    _phase3c_canary,
    _psa_boost_snippet,
    _restart_dapo_nats,
    _runner_exec,
    _runner_has_loader_image,
    _runner_type,
    _scrub,
    _wipe_orphaned_portal_pvcs,
    _write_dnsmasq_records,
    _write_runner_hosts,
)
from ._group import dapo


def _ensure_dap_namespace_privileged(ns: str, kube: str) -> None:
    """Create ``ns`` (idempotent) and force its Pod Security to privileged.

    DAP's sidecar injector adds an ``hzp-iam-proxy-init`` container that
    needs NET_ADMIN/NET_RAW. The cluster-wide PodSecurity default is
    ``baseline`` (Talos sets this admission default), which forbids those
    caps - so every StatefulSet/Deployment is rejected ("violates
    PodSecurity baseline ... must not include NET_ADMIN, NET_RAW") and
    the install deadlocks: Postgres/NATS/OpenSearch/Vault never get
    pods, so the db-init jobs wait forever. A per-namespace
    ``privileged`` label overrides the cluster default. Run BEFORE
    install-upgrade.sh so no workload is ever rejected.
    """
    cok, _, cerr = kubectl_cmd(["create", "namespace", ns], timeout=20, kubeconfig=kube)
    if not cok and "AlreadyExists" not in cerr:
        raise SddcError(f"Could not create namespace {ns}: {cerr.strip()[:200]}")
    lok, _, lerr = kubectl_cmd(
        [
            "label",
            "namespace",
            ns,
            "pod-security.kubernetes.io/enforce=privileged",
            "pod-security.kubernetes.io/warn=privileged",
            "pod-security.kubernetes.io/audit=privileged",
            "--overwrite",
        ],
        timeout=20,
        kubeconfig=kube,
    )
    if not lok:
        raise SddcError(f"Could not set privileged Pod Security on {ns}: {lerr.strip()[:200]}")
    click.echo(f"  namespace {ns}: Pod Security = privileged (DAP IAM proxy needs NET_ADMIN/NET_RAW)")


@dapo.command()
@click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
@click.option("--first-name", default="Brad", show_default=True)
@click.option("--last-name", default="Lay", show_default=True)
@click.option("--email", default="admin@sddc.info", show_default=True)
def install(cluster: str, first_name: str, last_name: str, email: str) -> None:
    """Phase 4: run Dell's install-upgrade.sh inside the dap-runner VM.

    \b
    Hard preconditions (refuses otherwise): dap-runner is a running VM,
    bundle staged, and the Phase-3c registry canary passes. Secrets come
    from the age store and are scrubbed from the persisted log.
    """
    if _runner_type() != "virtual-machine":
        raise SddcError(
            "dap-runner is not a running VM - `sddc dapo runner up` first "
            "(VM-only contract: install-upgrade.sh needs privileged host-net docker)."
        )
    extract = DEFAULT_BUNDLE.parent / "extract" / "install-upgrade.sh"
    if not extract.exists():
        raise SddcError(f"Bundle not staged ({extract} missing) - run `sddc dapo stage`.")

    config = load_cluster_config(cluster=cluster)
    domain = config.get("cluster", {}).get("domain", "sddc.info")
    reg_pw = get_credential("DAP_REGISTRY_PASSWORD")
    if not reg_pw:
        raise SddcError("DAP_REGISTRY_PASSWORD not set - `sddc creds set-from-file DAP_REGISTRY_PASSWORD ...`.")

    # Pin DAP hostnames in the runner's /etc/hosts so the canary +
    # install-upgrade.sh resolve registry.sddc.info etc. (the runner's
    # DHCP DNS doesn't serve the lab-local sddc.info records).
    mlb = config.get("metallb", {})
    hosts: dict[str, str] = {}
    if mlb.get("registry_ip"):
        hosts[f"registry.{domain}"] = mlb["registry_ip"]
    if mlb.get("istio_ingress_ip"):
        for h in (
            f"dap-orchestrator.{domain}",
            f"mtls-dap-orchestrator.{domain}",
            f"mtls-recovery-dap-orchestrator.{domain}",
        ):
            hosts[h] = mlb["istio_ingress_ip"]
    kube = str(cluster_kubeconfig(None if cluster == "lab-current" else cluster))
    # dap-portal resolves to the MetalLB-fronted HAProxy PROXY-protocol
    # front (`sddc k8s deploy-portal-proxy`), NOT ingress-nginx:
    # FQDN-mode portal-nginx:443 requires PROXY protocol, which
    # ingress-nginx cannot send → 502 on the IAM token fetch. The
    # HAProxy front (metallb.portal_ip) speaks send-proxy-v2.
    if mlb.get("portal_ip"):
        hosts[f"dap-portal.{domain}"] = mlb["portal_ip"]
    _write_runner_hosts(hosts)

    registry_url = f"registry.{domain}"
    _phase3c_canary(registry_url, "dap", reg_pw)

    # incus file push --recursive of a dir creates <dest>/<srcbasename>;
    # pushing ~/dap/extract to dap-runner/root lands it at
    # /root/extract. Don't assume - locate install-upgrade.sh after the
    # push and use whatever dir it really landed in (incus nesting
    # semantics vary by version; the prior /root/dap-extract guess
    # produced "No such file or directory").
    ok, found, _ = _runner_exec(
        "find /root -maxdepth 3 -name install-upgrade.sh -printf '%h\\n' 2>/dev/null | head -1",
        exec_timeout=15,
    )
    rdir = found.strip()
    if not rdir:
        click.echo("Pushing extracted bundle into dap-runner (large; ~20 GB)...")
        rok, _, rerr = incus_cmd(
            ["file", "push", "--recursive", str(extract.parent), f"{RUNNER_NAME}/root"],
            timeout=3600,
        )
        if not rok:
            raise SddcError(f"Bundle push to runner failed: {rerr.strip()[:300]}")
        ok, found, _ = _runner_exec(
            "find /root -maxdepth 3 -name install-upgrade.sh -printf '%h\\n' 2>/dev/null | head -1",
            exec_timeout=20,
        )
        rdir = found.strip()
    if not rdir:
        _, ls, _ = _runner_exec("ls -la /root /root/* 2>&1 | head -30", exec_timeout=15)
        raise SddcError(f"install-upgrade.sh not found in runner after push. /root:\n{ls[:600]}")
    click.echo(f"  bundle in runner at {rdir}")

    # NOTE: install-upgrade.sh self-verifies - it is the first entry in
    # .resources/checksum.txt and its own validate_checksum() will fail
    # ("File is tampered") if we edit it. So we MUST NOT patch the
    # script. Instead the EO loader (started by the script as
    # `docker run ... -m 2g --cpus=2`, far too small to parse/push 126
    # images/~20 GB within its readonly 2400 s wall) is bumped LIVE via
    # `docker update` by a persistent watcher backgrounded inside the
    # runner alongside install-upgrade.sh. The watcher polls on a real
    # wall clock for the FULL install window and RE-applies the boost on
    # every RETRY recreation - the previous fixed 20-min `seq 1 600`
    # watcher expired ~18 min BEFORE the loader container was created
    # (the pre-loader 20 GB `docker load` runs ~38 min), so the loader
    # ran its whole push starved (6/126 in 13 min → ~4.5 h). The runner
    # is 8 vCPU/16 GiB so 12 GiB/8 CPU is available; the same logic is
    # exposed idempotently as `sddc dapo loader-boost` for rescuing an
    # already-running install. Registry also caches pushed layers.
    loader_boost = _loader_boost_snippet()
    # Backgrounded sibling: raise Keycloak's 500m CPU cap the moment the
    # vendor chart creates dsp-iam-login-svc, so it boots inside its
    # 315s startupProbe budget and never enters the SIGTERM restart-loop
    # that otherwise hangs `helm --wait dap-portal` until timeout.
    kc_boost = _keycloak_boost_snippet()
    # Backgrounded sibling: helm re-applies the dap-portal chart's
    # Namespace object and STRIPS the privileged PSA label set above, so
    # PSA reverts to baseline mid-install and DAP's NET_ADMIN/NET_RAW
    # pods + IAM webhook FailedCreate. Continuously re-assert it.
    psa_boost = _psa_boost_snippet()
    # Backgrounded sibling: DAP's HTTP-only iam-proxy mesh captures
    # Keycloak's raw-PostgreSQL outbound and resets it (EOFException
    # crash-loop → IAM tier + portal deadlock). Continuously exclude the
    # pod+service CIDRs from the proxy redirect and force JDBC
    # sslmode=disable so Keycloak's DB path is direct+plaintext (the
    # proven-good path). See the IAM_INJECT_CM block comment in _core.
    k8s_cfg = config.get("cluster", {}).get("kubernetes", {})
    _pod_cidr = k8s_cfg.get("pod_subnet", "10.244.0.0/16")
    _svc_cidr = k8s_cfg.get("service_subnet", "10.96.0.0/12")
    iam_db_bypass = _iam_db_bypass_snippet(exclude_cidrs=f"{_pod_cidr},{_svc_cidr}")
    # Backgrounded sibling: the native-edge-orchestrator chart applies
    # ~100 NetworkPolicies in dapo (incl. default-deny-all) that block
    # its OWN bootstrap Jobs from the k8s API on this Talos/CNI →
    # infra-status-config never advances → the whole orchestrator tier
    # deadlocks in Init:CreateContainerConfigError. Continuously clear
    # them (chart re-applies them through the long install). See the
    # _dapo_netpol_relax_snippet docstring.
    dapo_np_relax = _dapo_netpol_relax_snippet()

    params = {
        "NAMESPACE": "dapo",
        "PORTAL_NAMESPACE": "dapp",
        "EO_HOST": f"dap-orchestrator.{domain}",
        "PORTAL_HOST": f"dap-portal.{domain}",
        "PORTAL_COOKIE_DOMAIN": domain,
        "PORTAL_INGRESS_CLASS_NAME": "nginx",
        "IMAGE_REG_URL": f"{registry_url}/dap",
        "IMAGE_REG_USERNAME": "dap",
        "IMAGE_REG_PASSWORD": reg_pw,
        "REGISTRY_CERT_FILE_PATH": "/usr/local/share/ca-certificates/sddc-dap-ca.crt",
        # install-upgrade.sh's install-mode org step always POSTs to
        # *create* the org and `exit 1`s if the name already exists
        # (it only has a reuse path in upgrade mode; the script is
        # checksum-locked so we can't fix it). On the disposable test
        # cluster a unique per-run org name makes re-runs/resumes
        # idempotent-safe; the orphan orgs are harmless residue.
        "ORG_NAME": f"SDDC Lab {datetime.datetime.now(datetime.UTC).strftime('%Y%m%d-%H%M%S')}",
        "ORG_DESC": "On-prem DAP for the SDDC Talos cluster",
        "FIRST_NAME": first_name,
        "LAST_NAME": last_name,
        "USERNAME": "admin",
        "EMAIL": email,
        "OOB_ENABLED": "false",
        # install-upgrade.sh hard-caps the loader at IMAGE_LOADER_
        # COMPLETION_WAIT_MAX=2400s (40 min, readonly). 126 images /
        # ~20 GB at the default 5 push workers can't finish in 40 min →
        # "context deadline exceeded". Max out push concurrency (20) and
        # enable Dell's native retry (resumes; registry caches pushed
        # layers) so it completes within the cap.
        "IMAGE_LOADER_THREAD_COUNT": "20",
        "RETRY_ON_FAILURE": "true",
        "RETRY_ON_FAILURE_COUNT_MAX": "5",
    }
    # install-upgrade.sh validates KEYs against its VALID_PARAMETERS.
    # There is NO admin-password silent param - the DAP admin user's
    # password is set post-install via IAM, not the installer.
    # shell-quote each KEY=VALUE: ORG_NAME/ORG_DESC contain spaces and
    # the args go through `bash -lc` (unquoted "SDDC Lab" word-split →
    # install-upgrade.sh rejected the stray "Lab" token).
    kv = " ".join(shlex.quote(f"{k}={v}") for k, v in params.items())
    secrets = [reg_pw]

    # Clear install-upgrade.sh's in-cluster checkpoint
    # (configmap checkpoint-data in the NAMESPACE). It records phases
    # like INITIATE_EO_IMAGE_LOADER and survives in the *cluster* - but
    # our dap-runner is disposable: a recreated runner has an empty
    # docker, so resuming "past" the loader's `docker load` runs
    # `docker run hzp/eo-images-loader` against an image that isn't
    # there ("pull access denied"). A clean run each invocation is
    # correct + idempotent here (the registry caches already-pushed
    # layers, so the loader skips them fast on the fresh pass).
    # DAP's injected hzp-iam-proxy-init needs NET_ADMIN/NET_RAW; the
    # cluster default Pod Security is `baseline` (Talos), which rejects
    # it. Pin BOTH DAP namespaces to `privileged` BEFORE install-
    # upgrade.sh creates any workload - otherwise Postgres/NATS/etc.
    # never admit and the whole install deadlocks on db-init waits.
    for _ns in (params["NAMESPACE"], params["PORTAL_NAMESPACE"]):
        _ensure_dap_namespace_privileged(_ns, kube)
        # install-upgrade.sh doesn't create the `docker-secret` registry
        # pull secret (an earlier, checkpoint-skipped phase did) - so on a
        # loader-resume into a recreated namespace every pod dies
        # ImagePullBackOff. Recreate it deterministically before any
        # workload schedules. Idempotent.
        _ensure_registry_pull_secret(kube, _ns, registry_url, "dap", reg_pw)

    # The MutatingWebhookConfigurations for the iam sidecar-injectors
    # use a namespaceSelector that requires `hzp.iam.webhook/active=true`
    # AND `kubernetes.io/metadata.name=<ns>`. The chart sets the second
    # but never the first, so the dapo sidecar-injector silently never
    # fires for NEO workloads. Stamp the label on both DAP namespaces
    # so admission injection actually happens. Idempotent.
    _labeled = _label_dap_namespace_for_webhook_inject(
        kube, namespaces=(params["NAMESPACE"], params["PORTAL_NAMESPACE"])
    )
    if _labeled:
        click.echo(f"  labeled namespace(s) hzp.iam.webhook/active=true: {', '.join(_labeled)}")

    # Clear any Helm release stuck in pending-* (a SIGKILL'd prior
    # run on the kill-relaunch path leaves dap-portal in
    # pending-upgrade → install-upgrade.sh's parallel guard 0x01601000C
    # → exit 1). helm rollback can't fix it (immutable db-init Jobs);
    # deleting the aborted revision Secret reverts Helm to the last
    # good rev. Idempotent.
    _freed = _clear_pending_helm_locks(kube)
    if _freed:
        click.echo(f"  cleared stuck pending Helm release(s): {', '.join(_freed)}")

    # Wipe bitnami stateful PVCs orphaned by a prior uninstalled run.
    # `uninstall_portal` keeps PVCs; the next `helm --install`
    # regenerates passwords → stale PVC data (old password) makes
    # postgresql-repmgr crash-loop (repmgr auth fails), every db-init
    # hangs, Keycloak/IAM never come up. Skipped on a true in-place
    # resume (portal release == deployed). See PORTAL_STATEFUL in _core.
    _wiped = _wipe_orphaned_portal_pvcs(kube, params["PORTAL_NAMESPACE"])
    if _wiped:
        click.echo(f"  wiped {len(_wiped)} orphaned stateful PVC(s) for a clean re-init: {', '.join(_wiped)}")

    # Refresh mgmt's dnsmasq DAP records + the HAProxy portal front
    # here, not only in `prereqs`. A fresh `sddc dapo install` (e.g.
    # after a namespace teardown / IP change) otherwise inherits stale
    # DNS - dap-portal kept resolving to the old istio-ingress IP →
    # persistent portal 502 and install-upgrade.sh's IAM token fetch
    # ("is portal host reachable?") failing. _write_dnsmasq_records is
    # idempotent (restarts dnsmasq only when records actually change);
    # deploy-portal-proxy is idempotent (kubectl apply). The HAProxy
    # PROXY-protocol front lives in the portal namespace, so it is
    # destroyed by a dapp teardown and must be re-ensured per install.
    _dns = dap_host_records(config)
    if _dns and _write_dnsmasq_records(_dns):
        click.echo(f"  dnsmasq DAP records current ({len(_dns)})")
    _run_step(
        "k8s: ensure portal proxy-protocol front",
        ["k8s", "--cluster", cluster, "deploy-portal-proxy"],
        timeout=300,
    )

    nsp = params["NAMESPACE"]
    # Only wipe the checkpoint when the runner CAN'T safely resume past
    # the loader anyway (its docker lacks the EO loader image - e.g. a
    # freshly recreated runner). When the loader image IS present (the
    # runner persisted across a re-run), PRESERVE the checkpoint so
    # install-upgrade.sh resumes past the long loader/portal phases to
    # where it left off - minutes vs a full ~1-2 h re-run. Idempotent.
    if _runner_has_loader_image():
        click.echo("  loader image present in runner - preserving checkpoint (resume past loader)")
    else:
        kubectl_cmd(
            ["-n", nsp, "delete", "configmap", "checkpoint-data", "--ignore-not-found"],
            timeout=20,
            kubeconfig=kube,
        )
        click.echo(f"  no loader image in runner - cleared checkpoint for a fresh run (-n {nsp})")

    log_dir = _ensure_private_dir(SDDC_DAP_DIR / "install-logs")
    ts = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%S")
    log_path = log_dir / f"install-{ts}.log"

    # The EO image loader pushes ~70 images (~20 GB) to the
    # Linstor-replicated registry; a large layer can exceed the
    # loader's internal context deadline ("EO Image Loader has failed
    # ... context deadline exceeded"). install-upgrade.sh is
    # re-runnable and the registry caches already-pushed layers, so
    # each attempt RESUMES and makes monotonic progress. Retry that
    # specific transient class a bounded number of times; fail fast on
    # anything else.
    loader_transient = (
        "EO Image Loader has failed",
        "context deadline exceeded",
        "context cancelled",
    )
    scrubbed = ""
    attempts = 5
    for attempt in range(1, attempts + 1):
        click.echo(
            f"Running install-upgrade.sh in {RUNNER_NAME} (attempt {attempt}/{attempts}, scrubbed log -> {log_path})..."
        )
        # 4h, not 2h: a healthy full NEO+portal install (loader → all
        # Helm releases → IAM client/secret bootstrap → DB inits) runs
        # long, and a raw exec timeout is FATAL here (not in
        # loader_transient → no retry). The first real run died at
        # exactly 7200s mid-deploy (most of it lost to the since-fixed
        # PodSecurity stall), leaving CreateContainerConfigError pods
        # because the IAM/secret steps never ran. Give a genuinely-long
        # but progressing install enough wall-clock to finish.
        ok, stdout, stderr = _runner_exec(
            f"{loader_boost} {kc_boost} {psa_boost} {iam_db_bypass} {dapo_np_relax} "
            f"cd {rdir} && bash install-upgrade.sh {kv}",
            exec_timeout=14400,
        )
        scrubbed = _scrub(stdout + "\n--- stderr ---\n" + stderr, secrets)
        log_path.write_text(scrubbed)
        os.chmod(log_path, 0o600)
        if ok:
            break
        if attempt < attempts and any(t in scrubbed for t in loader_transient):
            click.echo(
                "  image loader hit a transient deadline - resuming (registry caches pushed layers); retry in 20s..."
            )
            import time as _t

            _t.sleep(20)
            continue
        raise SddcError(f"install-upgrade.sh failed - see {log_path} (tail: {scrubbed[-300:]})")
    click.echo(f"DAP install completed. Log: {log_path}")

    # --- Post-install reconciliation -------------------------------------
    # These steps land deterministic fixes for the lab-cluster delta from
    # the chart's tested platforms (EKS/RKE). Each is idempotent. The
    # full chart-bug catalogue is in the sddc project memory dir:
    # project_dap_install_postmortem.md
    click.echo("\n=== Post-install reconciliation ===")

    _kc_state = _ensure_keycloak_hostname_pinned(kube)
    click.echo(f"  Keycloak HOSTNAME pinned: {_kc_state}")

    _wh_state = _ensure_dapo_webhook_cert_valid(kube)
    click.echo(f"  dapo iam-webhook TLS: {_wh_state}")

    if _restart_dapo_nats(kube):
        click.echo("  dapo NATS jetstream: restarted to load accounts config")

    # vault HA fragility (chart bug #1): patch bootstrap to wait only
    # on the unsealed leader, patch dapp/edgevault Service selector +
    # readinessProbe so traffic only routes to unsealed pods and helm
    # --wait converges.
    click.echo(f"  dapp vault-bootstrap N-of-1: {_ensure_dapp_vault_bootstrap_single_pod(kube)}")
    click.echo(f"  dapp edgevault Service: {_ensure_dapp_edgevault_service_unsealed_only(kube)}")
    click.echo(f"  dapp edgevault readiness: {_override_dapp_edgevault_vault_readiness(kube)}")

    # opensearch-manage TLS race (chart bug #5): force-complete in both
    # namespaces. Names differ per chart.
    click.echo(
        "  dapp opensearch-manage: "
        + _force_complete_opensearch_manage_job(kube, "dapp", "dsp-portal-opensearch-manage")
    )
    click.echo(
        "  dapo opensearch-manage: "
        + _force_complete_opensearch_manage_job(kube, "dapo", "eo-management-opensearch-manage")
    )

    # pgpool starts before postgresql-credentials-bootstrap creates the
    # service users; rolling-restart so pool_passwd picks them up.
    click.echo("  dapp pgpool refresh: " + _restart_dapp_pgpool_for_service_users(kube, "dapp"))
    click.echo("  dapo pgpool refresh: " + _restart_dapp_pgpool_for_service_users(kube, "dapo"))

    # dap-orchestrator ingress class (chart bug #3): chart ships
    # ingressClassName=haproxy but the cluster has nginx. DNS is fixed
    # at config-emit time via dap_host_records.nginx_ingress_ip.
    click.echo("  dapo nginx-gw Ingress class: " + _ensure_dapo_orchestrator_ingress_class(kube))

    # Cert-SAN reissuance (chart bug #4, THE big one): reissue every
    # *-imtls-secret in dapo with a comprehensive SAN list so iam-proxy
    # pod-IP-DNS verification succeeds.
    click.echo("  dapo *-imtls-secret reissue: " + _reissue_dapo_imtls_certs(kube))

    # Keycloak HA → 1 (chart bug #7): JGroups inter-pod TLS is broken,
    # cache replication fails, browser logins randomly bounce to dell.com.
    click.echo("  dsp-iam-login-svc replicas=1: " + _ensure_dsp_iam_login_single_replica(kube))

    # Configure the org realm: set the frontendUrl attribute (belt+
    # braces with KC_HOSTNAME) and disable brute-force protection so
    # the bootstrap admin can't be locked out during convergence.
    _portal_org_id = None
    try:
        ok_cm, out_cm, _ = kubectl_cmd(
            [
                "-n",
                params["NAMESPACE"],
                "get",
                "cm",
                "checkpoint-data",
                "-o",
                "jsonpath={.data.PORTAL_ORG_ID}",
            ],
            timeout=15,
            kubeconfig=kube,
        )
        if ok_cm and out_cm.strip():
            _portal_org_id = out_cm.strip()
    except Exception:
        _portal_org_id = None
    if _portal_org_id:
        if _configure_org_realm(kube, _portal_org_id):
            click.echo(f"  Keycloak realm {_portal_org_id}: frontendUrl set, brute-force disabled")
        else:
            click.echo(f"  WARNING: failed to configure realm {_portal_org_id} attributes")
        click.echo("  admin password: " + _ensure_dapo_admin_password(kube, _portal_org_id))
    else:
        click.echo("  WARNING: PORTAL_ORG_ID not in checkpoint - realm reconfigure + admin pw skipped")

    # Accept the EULA in the eo-initialization-svc DB so every future
    # user session lands post-agreement. Without this, /api/v2/endpoints
    # (and every other state-changing API) returns HTTP 401 because the
    # orchestrator's Lua filter rejects pre_agreement sessions. The
    # portal SPA's first-boot wizard normally walks an interactive user
    # through this; an unattended install never sees the wizard.
    click.echo("  EULA acceptance: " + _ensure_dapo_eula_accepted(kube))

    click.echo(f"\nVerify with: sddc dapo verify --cluster {cluster}")


@dapo.command()
@click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
@click.option("--redfish-count", default=0, type=int, help="Expected onboarded Redfish device count.")
def verify(cluster: str, redfish_count: int) -> None:
    """Phase 6: end-to-end DAP health smoke (idempotent, read-only)."""
    from sddc.tools.helm import helm_cmd
    from sddc.tools.kubectl import kubectl_cmd as _kc_cmd
    from sddc.tools.talosctl import cluster_kubeconfig

    config = load_cluster_config(cluster=cluster)
    domain = config.get("cluster", {}).get("domain", "sddc.info")
    kube = str(cluster_kubeconfig(None if cluster == "lab-current" else cluster))
    failures = 0

    def check(label: str, passed: bool, detail: str = "") -> None:
        nonlocal failures
        click.echo(f"  [{'PASS' if passed else 'FAIL'}] {label}{(' - ' + detail) if detail else ''}")
        if not passed:
            failures += 1

    click.echo(f"=== dapo verify (cluster={cluster}) ===")

    ok, out, _ = helm_cmd(["-n", "dapo", "status", "native-edge-orchestrator"], timeout=20, kubeconfig=kube)
    check("NEO helm release deployed", ok and "STATUS: deployed" in out)
    ok, out, _ = helm_cmd(["-n", "dapp", "status", "dap-portal"], timeout=20, kubeconfig=kube)
    check("portal helm release deployed", ok and "STATUS: deployed" in out)

    ok, out, _ = _kc_cmd(
        [
            "-n",
            "dapo",
            "get",
            "pods",
            "--field-selector=status.phase!=Running,status.phase!=Succeeded",
            "--no-headers",
        ],
        timeout=20,
        kubeconfig=kube,
    )
    non_running = len([ln for ln in out.splitlines() if ln.strip()]) if ok else -1
    check("0 non-running pods in dapo", non_running == 0, f"{non_running} not running")

    if _runner_type() == "virtual-machine":
        # /api/v2/health is auth-protected (returns 401 + X-Login-URL by
        # design). The chart's iam-proxy unauthenticated allowlist
        # exposes /admin/health/liveness - that's what oncall + helm
        # readiness probes hit. A 200 here proves the orchestrator
        # ingress chain (DNS → nginx LB → Ingress → nginx-gw → upstream)
        # is wired all the way to a healthy pod.
        ok, out, _ = _runner_exec(
            f"curl -ksI https://dap-orchestrator.{domain}/admin/health/liveness | head -1",
            exec_timeout=30,
        )
    else:
        ok, out = False, "no runner"
    check("orchestrator /admin/health/liveness", bool(ok) and "200" in out, out.strip())

    if redfish_count:
        # Mint a Bearer via the bootstrap client, then count Redfish
        # inventory entries. Credentials are fed to curl via `-K-`
        # (config from stdin) so they never appear in `/proc/<pid>/cmdline` -
        # `-u client_id:secret` and `--data-urlencode client_secret=...`
        # both expose the secret in argv.
        ok, out, _ = _runner_exec(
            "TOKEN=$(curl -K- -ks <<EOF | jq -r .access_token\n"
            f'url = "https://dap-orchestrator.{domain}/api/v2/oidc/token"\n'
            'request = "POST"\n'
            'data = "grant_type=client_credentials"\n'
            'user = "$DAPO_BOOTSTRAP_CLIENT_ID:$DAPO_BOOTSTRAP_CLIENT_SECRET"\n'
            "EOF\n"
            ")\n"
            f'curl -ks -H "Authorization: Bearer $TOKEN" '
            f'"https://dap-orchestrator.{domain}/api/v2/inventory/devices?type=Redfish" '
            "| jq '.items|length'",
            exec_timeout=60,
        )
        got = out.strip().splitlines()[-1] if ok and out.strip() else "?"
        check(f"{redfish_count} Redfish devices onboarded", got == str(redfish_count), f"got {got}")

    click.echo("")
    if failures:
        raise SddcError(f"{failures} verify check(s) failed.")
    click.echo("All DAP verify checks passed.")


@dapo.command(name="onboard-supermicro")
@click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
@click.option(
    "--probe",
    is_flag=True,
    help="Pull the orchestrator OpenAPI and print inventory/device endpoints; do NOT onboard.",
)
@click.option(
    "--endpoint",
    default=None,
    help="Confirmed inventory POST path (from --probe + one manual BMC test, per the plan).",
)
@click.option(
    "--node",
    "node_sel",
    multiple=True,
    help="BMC hostname(s) to target, e.g. console-node1. Repeat. Default: all.",
)
@click.option("--insecure/--secure", default=True, help="Skip TLS verify (self-signed sddc-dap CA).")
def onboard_supermicro(cluster, probe, endpoint, node_sel, insecure):
    """Phase 5: register the Supermicro BMCs as Redfish endpoints.

    \b
    Plan-gated, codified: run with --probe first (pulls the live
    OpenAPI, lists inventory/device endpoints), manually register ONE
    BMC + confirm in the portal, then re-run with --endpoint <path> to
    onboard the rest idempotently (POST new / PATCH existing).
    BMC auth: admin / DAPO_BMC_PASSWORD (verified), then REDFISH_*.
    """
    import httpx

    from sddc.tools.redfish import RedfishClient

    config = load_cluster_config(cluster=cluster)
    domain = config.get("cluster", {}).get("domain", "sddc.info")
    base = f"https://dap-orchestrator.{domain}"

    cid = get_credential("DAPO_BOOTSTRAP_CLIENT_ID")
    csec = get_credential("DAPO_BOOTSTRAP_CLIENT_SECRET")
    if not (cid and csec):
        raise SddcError("DAPO_BOOTSTRAP_CLIENT_ID/SECRET not set - `sddc creds set` them.")

    verify = not insecure
    with httpx.Client(verify=verify, timeout=30) as cx:
        tr = cx.post(
            f"{base}/api/v2/oidc/token",
            data={"grant_type": "client_credentials"},
            auth=(cid, csec),
        )
        if tr.status_code != 200:
            raise SddcError(f"OIDC token failed: HTTP {tr.status_code} {tr.text[:200]}")
        token = tr.json().get("access_token")
        if not token:
            raise SddcError(f"No access_token in OIDC response: {tr.text[:200]}")
        headers = {"Authorization": f"Bearer {token}"}

        if probe:
            r = cx.get(f"{base}/openapi/v2", headers=headers)
            r.raise_for_status()
            spec = r.json()
            _ensure_private_dir(SDDC_DAP_DIR)
            out = SDDC_DAP_DIR / "dapo-openapi.json"
            out.write_text(json.dumps(spec, indent=2))
            paths = spec.get("paths", {})
            cand = sorted(p for p in paths if re.search(r"inventor|device|redfish|target", p, re.I))
            click.echo(f"OpenAPI saved -> {out}\nCandidate inventory/device endpoints:")
            for p in cand:
                methods = ",".join(sorted(m.upper() for m in paths[p] if m in ("get", "post", "patch", "put")))
                click.echo(f"  {p}  [{methods}]")
            click.echo(
                "\nNext: manually register ONE BMC against the right POST path, confirm in "
                "the portal, then re-run with --endpoint <path>."
            )
            return

        if not endpoint:
            raise SddcError(
                "Refusing to onboard without --endpoint. Run `--probe` first, confirm the API "
                "contract with one manual BMC registration, then pass --endpoint <path>."
            )

        nodes = [n for n in load_nodes() if n.console_ip]
        if node_sel:
            want = set(node_sel)
            nodes = [n for n in nodes if n.hostname in want or n.os_hostname in want]
        if not nodes:
            raise SddcError("No matching BMC nodes (console_ip) in nodes.json.")

        try:
            host_user, host_pw = load_credentials()
        except Exception:
            host_user, host_pw = "", ""
        cred_attempts = _bmc_creds_for(host_user, host_pw)
        if not cred_attempts:
            raise SddcError("No BMC credentials (DAPO_BMC_PASSWORD or REDFISH_*) available.")

        existing: dict[str, str] = {}
        lr = cx.get(f"{base}{endpoint}", headers=headers)
        if lr.status_code == 200:
            body = lr.json()
            items = body.get("items") if isinstance(body, dict) else body
            for d in items or []:
                addr = d.get("address") or d.get("bmcAddress") or d.get("endpoint") or ""
                if addr:
                    existing[addr] = d.get("id") or d.get("uuid") or ""

        ok_n = 0
        for node in nodes:
            ip = node.console_ip
            sys0: dict = {}
            used = None
            for user, pw, label in cred_attempts:
                try:
                    rc = RedfishClient(ip, user, pw)
                    systems = rc.get("/redfish/v1/Systems")
                    members = systems.get("Members", [])
                    sys0 = rc.get(members[0]["@odata.id"]) if members else {}
                    used = (user, pw, label)
                    break
                except Exception as e:
                    last = e
            if used is None:
                click.echo(f"  [SKIP] {ip} ({node.hostname}): Redfish probe failed: {last}")
                continue
            user, pw, label = used
            payload = {
                "name": node.hostname or ip,
                "protocol": "Redfish",
                "address": f"https://{ip}",
                "credentials": {"username": user, "password": pw},
                "vendor": sys0.get("Manufacturer", "Supermicro"),
                "model": sys0.get("Model"),
                "serialNumber": sys0.get("SerialNumber"),
                "tags": ["site:sddc-lab", "vendor:supermicro", "role:hypervisor-host"],
            }
            match = next((eid for a, eid in existing.items() if ip in a), None)
            if match:
                pr = cx.patch(f"{base}{endpoint}/{match}", headers=headers, json=payload)
                act = "PATCH"
            else:
                pr = cx.post(f"{base}{endpoint}", headers=headers, json=payload)
                act = "POST"
            if pr.status_code in (200, 201, 204):
                click.echo(
                    f"  [ OK ] {node.hostname} ({ip}) {act} via {label} - {payload['vendor']} {payload.get('model')}"
                )
                ok_n += 1
            else:
                click.echo(f"  [FAIL] {node.hostname} ({ip}) {act}: HTTP {pr.status_code} {pr.text[:160]}")

        click.echo(
            f"\nOnboarded {ok_n}/{len(nodes)} BMC(s). "
            f"Verify: sddc dapo verify --cluster {cluster} --redfish-count {len(nodes)}"
        )
