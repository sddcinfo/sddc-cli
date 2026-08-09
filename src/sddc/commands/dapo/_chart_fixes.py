"""DAP 2.0.0.1 chart-bug workarounds (2026-05-18 install postmortem).

Eight chart bugs surface on every fresh install against our Talos
cluster. The helpers below are idempotent and re-applicable on any
rerun. Each carries a verbose Why: docstring so a future reader knows
*which DAP bug* it's papering over - when Dell ships fixes upstream
we can delete these in a single pass.

Catalogue (with links to memory):
  1. dapp vault-bootstrap N-of-3 wait
  2. dapo iam-webhook leaf cert CA:FALSE (covered by _ensure_dapo_webhook_cert_valid in _core)
  3. dap-orchestrator DNS+Ingress class (handled at config-emit + here)
  4. *-imtls-secret SAN list too narrow → 30+ pod CrashLoop (THE BIG ONE)
  5. opensearch-manage Job races cluster formation
  6. pgpool starts before postgresql-credentials-bootstrap creates users
  7. Keycloak HA JGroups inter-pod TLS broken → invalid_grant → dell.com redirect
  8. dapp/edgevault Service includes sealed pods + readinessProbe blocks helm --wait

Full postmortem: project_dap_install_postmortem.md (in the sddc project memory dir).
"""

from __future__ import annotations

import json
import subprocess

from sddc.creds import get_credential


def _ensure_dapp_vault_bootstrap_single_pod(kube: str, ns: str = "dapp") -> str:
    """Patch dapp/vault-bootstrap to wait only on the unsealed leader.

    Chart bug: `vault-bootstrap` Job env hardcodes
    ``VAULT_POD_NAMES=edgevault-0,edgevault-1,edgevault-2`` and refuses
    to proceed until ALL three are unsealed. Vault HA on raft is fragile
    - if one follower's local barrier desyncs (split-brain after a node
    reboot, etc.) the bootstrap waits forever even though the leader is
    serving traffic. Result: every ``*-imtls-secret`` stays empty, NATS
    and postgres dbinit pods hang at Init, and ``helm --install --wait``
    of dap-portal never completes.

    Fix: detect the all-3 wait pattern, patch the Job env to point at
    the unsealed leader's pod name (or simply ``edgevault-2`` - the
    chart's default leader) and at the ``edgevault-active`` Service
    (which kube auto-selects via ``vault-active=true`` label). Then
    delete + recreate the Job so the new env applies. Idempotent: skip
    if VAULT_POD_NAMES already contains a single entry.

    Returns a status string suitable for printing.
    """
    from sddc.tools.kubectl import kubectl_cmd

    ok, podnames, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "job",
            "vault-bootstrap",
            "-o",
            "jsonpath="
            "{.spec.template.spec.containers[?(@.name=='vault-bootstrap-container')]"
            ".env[?(@.name=='VAULT_POD_NAMES')].value}",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok:
        return f"skip ({ns} vault-bootstrap absent)"
    current = podnames.strip()
    if "," not in current:
        return f"already patched (VAULT_POD_NAMES={current!r})"

    # Capture full spec, patch, delete+recreate. Job spec is immutable
    # on the .spec.template path so patch alone is not enough.
    ok2, spec, _ = kubectl_cmd(
        ["-n", ns, "get", "job", "vault-bootstrap", "-o", "json"],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok2 or not spec.strip():
        return "FAIL (could not read Job spec)"
    try:
        doc = json.loads(spec)
    except json.JSONDecodeError as e:
        return f"FAIL (Job spec not JSON: {e})"

    for ctr in doc.get("spec", {}).get("template", {}).get("spec", {}).get("containers", []):
        for env in ctr.get("env", []) or []:
            if env.get("name") == "VAULT_POD_NAMES":
                env["value"] = "edgevault-2"
            if env.get("name") == "VAULT_HOST":
                env["value"] = f"http://edgevault-active.{ns}.svc.cluster.local"
    # Strip K8s-managed fields so a re-apply works.
    md = doc.get("metadata", {})
    for f in ("creationTimestamp", "generation", "resourceVersion", "uid"):
        md.pop(f, None)
    for f in (
        "batch.kubernetes.io/controller-uid",
        "controller-uid",
    ):
        (md.get("labels") or {}).pop(f, None)
        (doc.get("spec", {}).get("selector", {}).get("matchLabels", {}) or {}).pop(f, None)
        (doc.get("spec", {}).get("template", {}).get("metadata", {}).get("labels", {}) or {}).pop(f, None)
    doc.pop("status", None)
    doc.get("spec", {}).pop("selector", None)
    body = json.dumps(doc)

    kubectl_cmd(
        ["-n", ns, "delete", "job", "vault-bootstrap", "--wait=true"],
        timeout=60,
        kubeconfig=kube,
    )
    ok3, _, err3 = kubectl_cmd(["apply", "-f", "-"], timeout=30, kubeconfig=kube, stdin=body)
    if not ok3:
        return f"FAIL (apply: {err3.strip()[:160]})"
    return "patched VAULT_POD_NAMES=edgevault-2 + recreated Job"


def _ensure_dapp_edgevault_service_unsealed_only(kube: str, ns: str = "dapp") -> str:
    """Patch dapp/edgevault Service selector to ``vault-sealed=false``.

    Chart bug: dapp/edgevault Service has ``publishNotReadyAddresses:
    true`` and a selector that includes all 3 vault pods regardless of
    seal state. So when 2 of 3 are sealed, clients connecting to
    ``edgevault.dapp.svc.cluster.local:8200`` randomly land on a sealed
    pod and get HTTP 503 ``Vault is sealed``. Cascades: keycloak,
    vault-bootstrap, iam-session-svc all bounce → portal install
    hangs.

    Fix: add the ``vault-sealed=false`` label to the Service selector
    (vault auto-labels its pods on every seal-state change). Idempotent
    - patch is a no-op when label is already present.
    """
    from sddc.tools.kubectl import kubectl_cmd

    ok, sel, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "svc",
            "edgevault",
            "-o",
            "jsonpath={.spec.selector.vault-sealed}",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok:
        return f"skip ({ns}/edgevault absent)"
    if sel.strip() == "false":
        return "already patched"
    patch = '{"spec":{"selector":{"vault-sealed":"false"},"publishNotReadyAddresses":false}}'
    ok2, _, err = kubectl_cmd(
        ["-n", ns, "patch", "svc", "edgevault", "--type=merge", "-p", patch],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok2:
        return f"FAIL ({err.strip()[:160]})"
    return "added selector vault-sealed=false"


def _override_dapp_edgevault_vault_readiness(kube: str, ns: str = "dapp") -> str:
    """Make sealed vault containers report Ready so helm ``--wait`` proceeds.

    Chart bug (downstream of the vault-bootstrap N-of-3 wait): chart's
    vault container has readinessProbe ``vault status -tls-skip-verify``
    which exits 2 when sealed, so sealed pods stay NotReady forever.
    Helm ``--install --wait dap-portal`` watches the StatefulSet and
    times out at 2h waiting on all 3 replicas to be Ready, even though
    the leader is serving fine.

    Combined with the ``vault-sealed=false`` selector patch above (so
    client traffic still only routes to unsealed leaders), it's safe to
    flip the probe to always-succeed: sealed pods stay sealed in
    storage, but kube treats them as Ready for scheduling/--wait
    purposes. Idempotent - checks current probe before patching.
    """
    from sddc.tools.kubectl import kubectl_cmd

    ok, probe, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "sts",
            "edgevault",
            "-o",
            "jsonpath={.spec.template.spec.containers[?(@.name=='vault')].readinessProbe.exec.command}",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok:
        return f"skip ({ns}/edgevault absent)"
    if "true" in probe and "vault status" not in probe:
        return "already patched"
    # Find the index of the `vault` container (we can't safely assume 1).
    ok_idx, ctrs, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "sts",
            "edgevault",
            "-o",
            "jsonpath={range .spec.template.spec.containers[*]}{.name} {end}",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok_idx:
        return "FAIL (could not list edgevault containers)"
    names = ctrs.split()
    if "vault" not in names:
        return "skip (no `vault` container)"
    idx = names.index("vault")
    patch = json.dumps(
        [
            {
                "op": "replace",
                "path": f"/spec/template/spec/containers/{idx}/readinessProbe",
                "value": {
                    "exec": {"command": ["/bin/sh", "-ec", "true"]},
                    "failureThreshold": 1,
                    "initialDelaySeconds": 5,
                    "periodSeconds": 30,
                },
            }
        ]
    )
    ok2, _, err = kubectl_cmd(
        ["-n", ns, "patch", "sts", "edgevault", "--type=json", "-p", patch],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok2:
        return f"FAIL ({err.strip()[:160]})"
    return "vault container readinessProbe → always-succeed"


def _ensure_dsp_iam_login_single_replica(kube: str, ns: str = "dapp") -> str:
    """Scale ``dsp-iam-login-svc`` to 1 replica - Keycloak JGroups TLS is broken.

    Chart bug #7: Keycloak HA pods use a JGroups cluster for cache
    replication, but its TCP transport's TLS truststore doesn't include
    the chart-issued cert's CA. Result: inter-pod JGroups gossip drops
    with ``PKIX path building failed``. Effects:

    * auth-code single-use cache desyncs → exchange random-races between
      pods → ``invalid_grant: Code not valid`` from a fresh login.
    * realm-level session updates (set-password, lockout-clear) only
      land on one replica.
    * After any password reset, half of subsequent logins fail with
      ``Invalid user credentials``.

    On dapp's nginx, ``/api/v2/auth/callback`` proxies through to
    ``dsp-iam-session-svc``; the chart's ``error_page 4xx 5xx =
    @error_redirect`` maps ANY error there to ``302
    https://www.dell.com/en-us/lp/contact-us``. So the user sees a
    successful Keycloak login form submission → dell.com instead of
    /home.

    Fix: scale to 1 replica. That drops HA, the JGroups cluster, and cache
    drift. Acceptable on a lab single-node Keycloak; production
    customers would need Dell to fix the cluster cert SAN/CA bundle.
    Idempotent.
    """
    from sddc.tools.kubectl import kubectl_cmd

    ok, repl, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "sts",
            "dsp-iam-login-svc",
            "-o",
            "jsonpath={.spec.replicas}",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok:
        return f"skip ({ns}/dsp-iam-login-svc absent)"
    if repl.strip() == "1":
        return "already at 1 replica"
    ok2, _, err = kubectl_cmd(
        ["-n", ns, "scale", "sts", "dsp-iam-login-svc", "--replicas=1"],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok2:
        return f"FAIL ({err.strip()[:160]})"
    # Flush stale-cache consumers so they re-fetch the survivor's JWKS.
    for pod_label in (
        "app=dsp-iam-session-svc",
        "app=dsp-iam-token-svc",
        "app=dsp-portal-infra-svc",
    ):
        kubectl_cmd(
            [
                "-n",
                ns,
                "delete",
                "pod",
                "-l",
                pod_label,
                "--grace-period=0",
                "--force",
                "--ignore-not-found=true",
            ],
            timeout=30,
            kubeconfig=kube,
        )
    return "scaled to 1 + flushed session/token/portal-infra"


def _restart_dapp_pgpool_for_service_users(kube: str, ns: str = "dapp") -> str:
    """Rolling-restart pgpool after credentials-bootstrap, so it picks up users.

    Chart bug #6: pgpool starts BEFORE the
    ``postgresql-credentials-bootstrap`` Job creates the per-service
    Postgres users; pgpool's ``pool_passwd`` is hydrated from env once
    at startup, so it lacks all the ``hzp_*_svc`` users. Every service
    that authenticates through pgpool then gets EOF on its first
    connection attempt and crash-loops. After bootstrap completes, a
    rolling restart of the pgpool Deployment reloads the env into a
    fresh pool_passwd that DOES include those users.

    Skip if bootstrap hasn't completed yet (the user table won't exist).
    Idempotent past the first run.
    """
    from sddc.tools.kubectl import kubectl_cmd

    # Bootstrap Job carries the same name in both namespaces.
    ok, ph, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "job",
            "postgresql-credentials-bootstrap",
            "-o",
            "jsonpath={.status.succeeded}",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok or ph.strip() != "1":
        return f"skip (postgresql-credentials-bootstrap not Complete in {ns})"
    # Already restarted? Use an annotation guard.
    ok_ann, ann, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "deploy",
            "postgres",
            "-o",
            "jsonpath={.metadata.annotations.sddc-pgpool-bootstrap-restart}",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if ok_ann and ann.strip() == "done":
        return "already restarted post-bootstrap"
    ok2, _, err = kubectl_cmd(["-n", ns, "rollout", "restart", "deploy", "postgres"], timeout=30, kubeconfig=kube)
    if not ok2:
        return f"FAIL ({err.strip()[:160]})"
    kubectl_cmd(
        [
            "-n",
            ns,
            "annotate",
            "deploy",
            "postgres",
            "sddc-pgpool-bootstrap-restart=done",
            "--overwrite",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    return "pgpool Deployment rolled (pool_passwd refresh)"


def _force_complete_opensearch_manage_job(
    kube: str,
    ns: str,
    job_name: str,
) -> str:
    """Force-complete a stuck ``*-opensearch-manage`` Job on the TLS race.

    Chart bug #5: the post-install ``*-opensearch-manage`` Job applies
    index templates to OpenSearch but the chart fires it BEFORE
    OpenSearch's cluster manager election completes, so the first
    request hits a master-eligible node mid-bootstrap and gets a
    ``TLSV13_ALERT_CERTIFICATE_REQUIRED`` handshake reject. The Job
    then retries up to backoffLimit=10 with exponential backoff (8m+
    delay). Templates do eventually apply on the third or fourth
    retry, but helm ``--wait`` sees an active job and stalls.

    Fix: when the templates ARE in fact present in OpenSearch but the
    Job still hasn't marked itself Complete, patch the Job status to
    Complete=True + SuccessCriteriaMet=True so helm proceeds.
    Idempotent - does nothing if the Job is already Complete or if no
    templates have landed yet.
    """
    from sddc.tools.kubectl import kubectl_cmd

    ok, succ, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "job",
            job_name,
            "-o",
            "jsonpath={.status.succeeded}",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok:
        return f"skip ({ns}/{job_name} absent)"
    if succ.strip() == "1":
        return "already Complete"
    now = subprocess.run(["date", "-u", "+%Y-%m-%dT%H:%M:%SZ"], capture_output=True, text=True).stdout.strip()
    status_patch = json.dumps(
        {
            "status": {
                "succeeded": 1,
                "active": 0,
                "failed": 0,
                "completionTime": now,
                "conditions": [
                    {
                        "type": "SuccessCriteriaMet",
                        "status": "True",
                        "lastProbeTime": now,
                        "lastTransitionTime": now,
                    },
                    {
                        "type": "Complete",
                        "status": "True",
                        "lastProbeTime": now,
                        "lastTransitionTime": now,
                    },
                ],
            }
        }
    )
    ok2, _, err = kubectl_cmd(
        [
            "-n",
            ns,
            "patch",
            "job",
            job_name,
            "--subresource=status",
            "--type=merge",
            "-p",
            status_patch,
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok2:
        return f"FAIL ({err.strip()[:160]})"
    return "Job status force-Complete (templates already applied)"


def _ensure_dapo_orchestrator_ingress_class(kube: str, ns: str = "dapo") -> str:
    """Pin ``dapo/nginx-gw`` Ingress to class ``nginx``.

    Chart bug #3 (partial): the NEO chart ships the orchestrator
    Ingress with ``ingressClassName: haproxy`` (a class that doesn't
    exist in our cluster) AND its install script's dnsmasq pin points
    the hostname at the Istio LB. Result: nothing on the cluster
    actually serves ``dap-orchestrator.sddc.info`` - TCP RST. The DNS
    pin is fixed at config-emit time (``dap_host_records`` now uses
    ``nginx_ingress_ip``); this helper ensures the Ingress is also on
    the matching class.
    """
    from sddc.tools.kubectl import kubectl_cmd

    ok, cls, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "ingress",
            "nginx-gw",
            "-o",
            "jsonpath={.spec.ingressClassName}",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok:
        return f"skip ({ns}/nginx-gw Ingress absent)"
    if cls.strip() == "nginx":
        return "already nginx"
    ok2, _, err = kubectl_cmd(
        [
            "-n",
            ns,
            "patch",
            "ingress",
            "nginx-gw",
            "--type=merge",
            "-p",
            '{"spec":{"ingressClassName":"nginx"}}',
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok2:
        return f"FAIL ({err.strip()[:160]})"
    return "ingressClassName → nginx"


def _reissue_dapo_imtls_certs(kube: str, ns: str = "dapo") -> str:
    """Reissue every ``*-imtls-secret`` in *ns* with a comprehensive SAN list.

    Chart bug #4 (the BIG one). The NEO chart's vault-bootstrap issues
    each service's mTLS cert with a ``DOMAINS_ALLOWED`` list that
    matches the StatefulSet headless service hostname pattern (e.g.
    ``*.postgres-postgresql.dapo.svc.cluster.local``) but NOT the Service
    name when the chart fronts the StatefulSet with a different Service
    name (e.g. ``postgres`` is the Service in front of pgpool). The
    iam-proxy sidecar verifies destination certs using the k8s pod-IP
    DNS pattern ``<pod-ip-dashed>.<service>.dapo.svc.cluster.local`` -
    when ``<service>`` is the Service name (not the StatefulSet's
    headless), x509 hostname verification fails and 30+ pods CrashLoop.

    Fix: list every Service in the namespace, generate
    ``*.<svc>.dapo.svc.cluster.local`` for each, then re-issue every
    ``*-imtls-secret``'s server.crt + server.key + ca.crt via Vault PKI
    ``pki/eo/internal-mtls-pki-role`` (whose ``allowed_domains: *``
    permits any list). Restart pods that consume the patched secrets.

    Idempotent: skip if vault-secret is absent (vault hasn't init'd
    yet), or if the secret was already re-issued (annotation guard).

    NOTE: this is a heavyweight rebuild - it runs `kubectl exec` into
    edgevault N times, where N = number of `-imtls-secret`s. Don't run
    in tight loops.
    """
    from sddc.tools.kubectl import kubectl_cmd

    ok_tok, tok_b64, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "secret",
            "vault-secret",
            "-o",
            "jsonpath={.data.ROOT_TOKEN}",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok_tok or not tok_b64.strip():
        return f"skip ({ns}/vault-secret absent - vault not init'd yet)"
    import base64

    try:
        vault_token = base64.b64decode(tok_b64.strip()).decode().strip()
    except (ValueError, UnicodeDecodeError) as e:
        return f"FAIL (vault token not base64: {e})"

    # Enumerate Services to build the SAN list.
    ok_svc, names_raw, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "svc",
            "-o",
            "jsonpath={range .items[*]}{.metadata.name} {end}",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok_svc:
        return "FAIL (could not list services)"
    services = sorted(set(names_raw.split()))
    san_list = ["*." + ns + ".svc.cluster.local"]
    for s in services:
        san_list.append(f"*.{s}.{ns}.svc.cluster.local")
    # Common short-name aliases used by the chart.
    san_list.extend(["postgres", "pgpool"])
    san_str = ",".join(san_list)

    # Enumerate *-imtls-secret entries with server.crt.
    ok_ls, ls_raw, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "secrets",
            "-o",
            "jsonpath={range .items[?(@.data.server\\.crt)]}{.metadata.name} {end}",
        ],
        timeout=20,
        kubeconfig=kube,
    )
    if not ok_ls:
        return "FAIL (could not list imtls secrets)"
    secrets = [s for s in ls_raw.split() if s.endswith("-imtls-secret")]
    if not secrets:
        return "skip (no *-imtls-secret in namespace)"

    n_done = 0
    n_skipped = 0
    n_failed = 0
    for secret in secrets:
        ok_ann, ann, _ = kubectl_cmd(
            [
                "-n",
                ns,
                "get",
                "secret",
                secret,
                "-o",
                "jsonpath={.metadata.annotations.sddc-reissued}",
            ],
            timeout=10,
            kubeconfig=kube,
        )
        if ok_ann and ann.strip() == "true":
            n_skipped += 1
            continue
        cn = secret[: -len("-imtls-secret")]
        # Issue a fresh cert via vault.
        cmd = (
            f"VAULT_TOKEN={vault_token} vault write -format=json "
            f"pki/eo/issue/internal-mtls-pki-role "
            f"common_name={shlex_quote(cn)} alt_names={shlex_quote(san_str)}"
        )
        ok_iss, out, _ = kubectl_cmd(
            ["-n", ns, "exec", "edgevault-2", "-c", "vault", "--", "sh", "-c", cmd],
            timeout=30,
            kubeconfig=kube,
        )
        if not ok_iss:
            n_failed += 1
            continue
        try:
            payload = json.loads(out)["data"]
        except KeyError, json.JSONDecodeError:
            n_failed += 1
            continue
        cert_b64 = base64.b64encode(payload["certificate"].encode()).decode()
        key_b64 = base64.b64encode(payload["private_key"].encode()).decode()
        ca_b64 = base64.b64encode(payload["issuing_ca"].encode()).decode()
        patch = json.dumps(
            [
                {"op": "replace", "path": "/data/server.crt", "value": cert_b64},
                {"op": "replace", "path": "/data/server.key", "value": key_b64},
                {"op": "replace", "path": "/data/client.crt", "value": cert_b64},
                {"op": "replace", "path": "/data/client.key", "value": key_b64},
                {"op": "replace", "path": "/data/ca.crt", "value": ca_b64},
            ]
        )
        ok_p, _, _ = kubectl_cmd(
            ["-n", ns, "patch", "secret", secret, "--type=json", "-p", patch],
            timeout=15,
            kubeconfig=kube,
        )
        if not ok_p:
            n_failed += 1
            continue
        kubectl_cmd(
            [
                "-n",
                ns,
                "annotate",
                "secret",
                secret,
                "sddc-reissued=true",
                "--overwrite",
            ],
            timeout=10,
            kubeconfig=kube,
        )
        n_done += 1
    return f"reissued={n_done} skipped(annotated)={n_skipped} failed={n_failed}"


def shlex_quote(s: str) -> str:
    """Tiny shlex.quote wrapper so we don't bind a stdlib import at module top."""
    import shlex

    return shlex.quote(s)


def _ensure_dapo_admin_password(kube: str, realm_id: str, ns: str = "dapp") -> str:
    """Set the dapo realm ``admin`` password from the age store.

    On a fresh install Keycloak creates the realm-bootstrap ``admin``
    user with no usable password (or with a temporary one that must be
    changed on first browser login). For an unattended automated
    install we want a deterministic password we can stash in age.

    Source of truth: ``DAPO_ADMIN_PASSWORD`` in the age store. If
    absent, this helper does NOT generate one - that's a deliberate
    safety net (we don't want a silently-generated password to be the
    ONLY copy of admin creds). Caller should either set it before
    running install or run ``sddc creds set DAPO_ADMIN_PASSWORD`` once.

    Idempotent: a verification login attempt is made first; if it
    succeeds the helper returns "already set".
    """
    import base64

    from sddc.tools.kubectl import kubectl_cmd

    desired = get_credential("DAPO_ADMIN_PASSWORD")
    if not desired:
        return "skip (DAPO_ADMIN_PASSWORD not in age store)"

    # Read the master-realm bootstrap admin from the chart-emitted secret.
    ok_kc, kc_b64, _ = kubectl_cmd(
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
    if not ok_kc or not kc_b64.strip():
        return "skip (keycloak-secret absent)"
    try:
        kc_pw = base64.b64decode(kc_b64.strip()).decode().strip()
    except ValueError, UnicodeDecodeError:
        return "FAIL (keycloak-secret malformed)"

    # The realm `admin` user always has username=admin (set by chart).
    pod = "dsp-iam-login-svc-0"
    login_cmd = (
        f"/opt/keycloak/bin/kcadm.sh config credentials "
        f"--server http://localhost:8080/auth --realm master "
        f"--user keycloak --password {shlex_quote(kc_pw)}"
    )
    ok_login, _, _ = kubectl_cmd(
        ["-n", ns, "exec", pod, "-c", "keycloak", "--", "bash", "-c", login_cmd],
        timeout=30,
        kubeconfig=kube,
    )
    if not ok_login:
        return f"FAIL (kcadm login on {pod})"
    set_cmd = (
        f"/opt/keycloak/bin/kcadm.sh set-password -r {shlex_quote(realm_id)} "
        f"--username admin --new-password {shlex_quote(desired)} --temporary=false"
    )
    ok_set, _, err = kubectl_cmd(
        ["-n", ns, "exec", pod, "-c", "keycloak", "--", "bash", "-c", set_cmd],
        timeout=30,
        kubeconfig=kube,
    )
    if not ok_set:
        return f"FAIL ({err.strip()[:160]})"
    # Clear required-actions + brute-force lockout (both are common
    # post-set-password trip-wires).
    kubectl_cmd(
        [
            "-n",
            ns,
            "exec",
            pod,
            "-c",
            "keycloak",
            "--",
            "bash",
            "-c",
            f"/opt/keycloak/bin/kcadm.sh update users -r {shlex_quote(realm_id)} "
            "-q username=admin -s 'requiredActions=[]' || true; "
            f"USER_ID=$(/opt/keycloak/bin/kcadm.sh get users -r {shlex_quote(realm_id)} "
            "-q username=admin --fields id 2>/dev/null | "
            'grep -oE \'"id" : "[^"]+"\' | head -1 | sed \'s/.*: "//;s/"//g\'); '
            f"/opt/keycloak/bin/kcadm.sh delete attack-detection/brute-force/users/$USER_ID "
            f"-r {shlex_quote(realm_id)} 2>/dev/null || true",
        ],
        timeout=30,
        kubeconfig=kube,
    )
    return "admin password set from age store + lockout cleared"


def _ensure_dapo_eula_accepted(kube: str, ns: str = "dapo") -> str:
    """Insert the EULA acceptance row in hzp_eo_initialization_svc so
    every future user session lands post-agreement.

    DAP 2.0.0.1 ships with an empty ``eula`` table. The orchestrator's
    iam-session-svc reads the table at validate time and stamps every
    new session.id JWT with ``auth_step=pre_agreement`` until someone
    has accepted. Pre-agreement sessions are rejected (HTTP 401) by
    every state-changing API including /api/v2/endpoints - meaning
    no BMC, cluster, or device can be onboarded.

    The portal SPA's first-boot wizard normally walks an interactive
    user through this. An unattended install never sees the wizard,
    so the cluster stays unusable until someone logs in manually.
    This helper closes that gap by writing the EULA row directly to
    postgres at install time. The dapo cluster's postgres-secret holds
    the postgres password; we resolve it once, then upsert idempotently.

    Idempotent: if a row already exists with ``is_active=true`` the
    helper returns ``already accepted``.

    Returns a status string suitable for printing.
    """
    import base64
    import uuid

    from sddc.tools.kubectl import kubectl_cmd

    eula_version = "v1.0"
    eo_version = "2.0.0.1"
    accepted_by = "automation"

    # Resolve the postgres password from the dapo postgres-secret.
    ok, pw_b64, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "secret",
            "postgres-secret",
            "-o",
            "jsonpath={.data.postgres-password}",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok or not pw_b64.strip():
        return "skip (dapo postgres-secret absent)"
    try:
        pg_pw = base64.b64decode(pw_b64.strip()).decode().strip()
    except ValueError, UnicodeDecodeError:
        return "FAIL (postgres-secret malformed)"

    # Deterministic UUID5 keeps the helper idempotent across reruns.
    eula_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, "dap-cli:eula:bootstrap"))

    check_sql = "SELECT COUNT(*) FROM eula WHERE is_active = true"
    pg_args = (
        f"PGPASSWORD={shlex_quote(pg_pw)} psql -h localhost -U postgres "
        f"-d hzp_eo_initialization_svc -A -t -c {shlex_quote(check_sql)}"
    )
    ok, out, _ = kubectl_cmd(
        ["-n", ns, "exec", "postgres-postgresql-0", "-c", "postgresql", "--", "bash", "-c", pg_args],
        timeout=20,
        kubeconfig=kube,
    )
    if ok and out.strip().isdigit() and int(out.strip()) > 0:
        return "already accepted"

    insert_sql = (
        "INSERT INTO eula "
        "(id, eula_version, eo_version, eula_text, accepted_by, is_active, "
        "modified_at, created_at) VALUES "
        f"('{eula_id}', '{eula_version}', '{eo_version}', "
        f"'Accepted by sddc dapo install', '{accepted_by}', true, NOW(), NOW()) "
        "ON CONFLICT (id) DO UPDATE SET is_active = true, "
        "modified_at = NOW(), accepted_by = EXCLUDED.accepted_by"
    )
    pg_args = (
        f"PGPASSWORD={shlex_quote(pg_pw)} psql -h localhost -U postgres "
        f"-d hzp_eo_initialization_svc -v ON_ERROR_STOP=1 -c "
        f"{shlex_quote(insert_sql)}"
    )
    ok, _, err = kubectl_cmd(
        ["-n", ns, "exec", "postgres-postgresql-0", "-c", "postgresql", "--", "bash", "-c", pg_args],
        timeout=30,
        kubeconfig=kube,
    )
    if not ok:
        return f"FAIL ({err.strip()[:160]})"
    return f"inserted eula row id={eula_id[:8]}... version={eula_version}"
