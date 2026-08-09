"""Bash snippets composed into Dell's install-upgrade.sh runtime patches.

Each helper here renders a here-doc that we run on the dap-runner VM
during the install flow. Kept separate from ``_core`` so the latter
stays under the 1000-line hard limit. Behaviour is unchanged: this is
a mechanical extract.
"""

from __future__ import annotations

# Mirror the constants from _core.py here (snippet builders need them
# at default-arg eval time). Keeping these explicit avoids a circular
# import (_core imports snippet builders at top, so snippets can't
# import back from _core at module load).
LOADER_CONTAINER = "eo-images-loader"
LOADER_BOOST_CPUS = 8
LOADER_BOOST_MEM_GIB = 12
KEYCLOAK_NS = "dapp"
KEYCLOAK_STS = "dsp-iam-login-svc"
KEYCLOAK_BOOST_CPU = "4"
KEYCLOAK_BOOST_CPU_REQ = "1"
KEYCLOAK_STARTUP_FAILURE_THRESHOLD = 180
IAM_INJECT_CM = "iam-injection-specs"
IAM_WEBHOOK_DEPLOY = "hzp-iam-webhook"
KEYCLOAK_DB_URL_PROPS = "?sslmode=disable"


def _loader_boost_snippet(
    cpus: int = LOADER_BOOST_CPUS,
    mem_gib: int = LOADER_BOOST_MEM_GIB,
    max_secs: int = 14400,
    interval: int = 3,
    background: bool = True,
) -> str:
    """Persistent, wall-clock-bounded loader-boost watcher (shell).

    Replaces the original fixed ``for i in $(seq 1 600)`` (20-min)
    one-shot watcher, whose poll window expired ~18 min BEFORE the
    loader container was even created (the pre-loader 20 GB
    ``docker load`` runs ~38 min). The loader then ran its entire push
    at the starved 2 CPU / 2 GiB default (6/126 in 13 min → ~4.5 h).

    This watcher instead:
      * polls on a real wall clock for the FULL install window (covers
        the long pre-loader docker-load + the loader's readonly 2400 s
        cap + up to 5 RETRY attempts),
      * re-applies the boost whenever the container is below target -
        RETRY_ON_FAILURE destroys+recreates the loader at the default
        limits, so a one-shot boost would be lost on retry,
      * only ``docker update``s + echoes when actually below target
        (no per-tick churn once boosted).

    background=True ends with ``&`` so install-upgrade.sh runs
    concurrently (install() use); False blocks for the window (the
    ``sddc dapo loader-boost --watch`` use).
    """
    tgt = cpus * 1_000_000_000
    tmpl = (
        "( end=$(( $(date +%s) + __MAX__ )); "
        "while [ $(date +%s) -lt $end ]; do "
        'nc=$(docker inspect -f "{{.HostConfig.NanoCpus}}" __C__ 2>/dev/null || echo ""); '
        'if [ -n "$nc" ] && [ "$nc" -lt __TGT__ ] 2>/dev/null; then '
        "docker update --cpus __CPUS__ --memory __MEM__g --memory-swap __MEM__g __C__ "
        ">/dev/null 2>&1 && echo '[boost] __C__ -> __CPUS__cpu/__MEM__g'; fi; "
        "sleep __INT__; done )"
    )
    snippet = (
        tmpl.replace("__MAX__", str(max_secs))
        .replace("__TGT__", str(tgt))
        .replace("__CPUS__", str(cpus))
        .replace("__MEM__", str(mem_gib))
        .replace("__C__", LOADER_CONTAINER)
        .replace("__INT__", str(interval))
    )
    return snippet + " &" if background else snippet


def _keycloak_boost_snippet(
    cpu: str = KEYCLOAK_BOOST_CPU,
    cpu_req: str = KEYCLOAK_BOOST_CPU_REQ,
    failure_threshold: int = KEYCLOAK_STARTUP_FAILURE_THRESHOLD,
    ns: str = KEYCLOAK_NS,
    sts: str = KEYCLOAK_STS,
    max_secs: int = 14400,
    interval: int = 15,
    background: bool = True,
) -> str:
    """Persistent, wall-clock-bounded Keycloak boost watcher (shell).

    Sibling of _loader_boost_snippet, prepended to the install-upgrade.sh
    run (kubectl + kubeconfig are present in the runner). As soon as the
    vendor chart creates the ``dsp-iam-login-svc`` (Keycloak) StatefulSet
    it (a) raises its CPU and (b) - the deterministic fix -
    **relaxes the startupProbe failureThreshold**, BEFORE the pods get
    stuck. The chart's 315s startupProbe is too tight for Keycloak's
    legitimate ~330s cold boot (Quarkus build + realm import) regardless
    of CPU, so it would SIGTERM-loop and hang ``helm --wait dap-portal``
    until timeout. Patching the StatefulSet alone is NOT enough: a
    crash-looping pod restarts its container in-place with the OLD spec
    and the StatefulSet controller won't delete a "Running" pod to
    apply the new template - so after a corrective patch the snippet
    also deletes ``<sts>-0/-1`` so they're recreated with the
    relaxed probe. Idempotent: patches+recycles only while CPU *or*
    failureThreshold is off target (once on-target → no patch, no
    delete, no churn). Container index 0 == "keycloak" (single
    container). background=True ends with ``&`` to run concurrently
    with install-upgrade.sh.
    """
    patch = (
        '[{"op":"replace","path":"/spec/template/spec/containers/0/resources/limits/cpu",'
        '"value":"__CPU__"},'
        '{"op":"replace","path":"/spec/template/spec/containers/0/resources/requests/cpu",'
        '"value":"__REQ__"},'
        '{"op":"replace","path":"/spec/template/spec/containers/0/startupProbe/failureThreshold",'
        '"value":__FT__}]'
    )
    tmpl = (
        "( end=$(( $(date +%s) + __MAX__ )); "
        "while [ $(date +%s) -lt $end ]; do "
        "cur=$(kubectl -n __NS__ get statefulset __STS__ "
        '-o jsonpath="{.spec.template.spec.containers[0].resources.limits.cpu}" 2>/dev/null || echo ""); '
        "ft=$(kubectl -n __NS__ get statefulset __STS__ "
        '-o jsonpath="{.spec.template.spec.containers[0].startupProbe.failureThreshold}" 2>/dev/null || echo ""); '
        'if [ -n "$cur" ] && { [ "$cur" != "__CPU__" ] || [ "$ft" != "__FT__" ]; }; then '
        "kubectl -n __NS__ patch statefulset __STS__ --type=json -p '__PATCH__' >/dev/null 2>&1 "
        "&& { kubectl -n __NS__ delete pod __STS__-0 __STS__-1 --ignore-not-found --wait=false "
        ">/dev/null 2>&1; echo '[kc-boost] __STS__ cpu=__CPU__ ft=__FT__ +recycled-pods'; }; fi; "
        "sleep __INT__; done )"
    )
    snippet = (
        tmpl.replace(
            "__PATCH__",
            patch.replace("__CPU__", cpu).replace("__REQ__", cpu_req).replace("__FT__", str(failure_threshold)),
        )
        .replace("__MAX__", str(max_secs))
        .replace("__NS__", ns)
        .replace("__STS__", sts)
        .replace("__CPU__", cpu)
        .replace("__FT__", str(failure_threshold))
        .replace("__INT__", str(interval))
    )
    return snippet + " &" if background else snippet


def _psa_boost_snippet(
    namespaces=("dapp", "dapo"),
    max_secs: int = 14400,
    interval: int = 15,
    background: bool = True,
) -> str:
    """Persistent watcher that re-asserts privileged Pod Security (shell).

    install.py labels dapp/dapo ``pod-security.kubernetes.io/enforce=
    privileged`` BEFORE install-upgrade.sh - but the dap-portal Helm
    chart manages the Namespace object, so ``helm upgrade --install``
    re-applies it and STRIPS the label → PSA reverts to the cluster
    default ``baseline`` → DAP's hzp-iam-proxy-init (NET_ADMIN/NET_RAW)
    pods + the IAM webhook FailedCreate, deadlocking the install. A
    one-time pre-label can't survive that; like kc-boost this watcher
    re-applies the label within ``interval`` s whenever it's missing.
    Idempotent (only re-labels when != privileged). Prepended to
    install-upgrade.sh; background=True ends with ``&``.
    """
    nslist = " ".join(namespaces)
    tmpl = (
        "( end=$(( $(date +%s) + __MAX__ )); "
        "while [ $(date +%s) -lt $end ]; do "
        "for ns in __NSLIST__; do "
        "cur=$(kubectl get ns $ns "
        "-o jsonpath='{.metadata.labels.pod-security\\.kubernetes\\.io/enforce}' 2>/dev/null || echo \"\"); "
        'if [ "$cur" != "privileged" ]; then '
        "kubectl label ns $ns pod-security.kubernetes.io/enforce=privileged "
        "pod-security.kubernetes.io/warn=privileged pod-security.kubernetes.io/audit=privileged "
        '--overwrite >/dev/null 2>&1 && echo "[psa-boost] $ns -> privileged"; fi; '
        "done; sleep __INT__; done )"
    )
    snippet = tmpl.replace("__MAX__", str(max_secs)).replace("__NSLIST__", nslist).replace("__INT__", str(interval))
    return snippet + " &" if background else snippet


def _iam_db_bypass_snippet(
    exclude_cidrs: str,
    ns: str = KEYCLOAK_NS,
    sts: str = KEYCLOAK_STS,
    cm: str = IAM_INJECT_CM,
    webhook: str = IAM_WEBHOOK_DEPLOY,
    db_props: str = KEYCLOAK_DB_URL_PROPS,
    max_secs: int = 14400,
    interval: int = 15,
    background: bool = True,
) -> str:
    """Persistent watcher that frees Keycloak's DB path from the IAM mesh.

    Sibling of kc-boost/psa-boost, prepended to install-upgrade.sh. The
    DAP `hzp-iam-proxy` is an HTTP-only mTLS proxy and the injected
    iptables REDIRECT (ISTIO_SERVICE_CIDR=*) captures *all* outbound,
    including Keycloak's raw-PostgreSQL connection to pgpool - which the
    HTTP proxy cannot tunnel, so Keycloak crash-loops on `EOFException`
    and the whole IAM tier (hence the portal install) deadlocks. See the
    block comment by ``IAM_INJECT_CM`` for the full root cause.

    Each pass (idempotent - acts only while off-target, so no churn once
    converged):

    * ``cm/<cm>`` ``EXCLUDE_OUTBOUND_CIDR_LIST`` != ``exclude_cidrs``
      (the pod+service CIDRs) → patch it, ``rollout restart`` the
      injector webhook (it caches the spec at its own start), and
      recycle ``<sts>-0/-1`` so they're re-injected with the redirect
      exclusion. The redirect matches post-DNAT pod IPs, so the
      exclusion must be the CIDRs, not the pgpool ClusterIP /32.
    * Keycloak container env ``KC_DB_URL_PROPERTIES`` != ``db_props``
      → ``kubectl set env`` it (pgpool has ``ssl = off``; without
      ``?sslmode=disable`` the JDBC driver's SSL probe EOFs first) and
      recycle the Keycloak pods.
    * **Self-healing re-inject:** the redirect exclusion only lands on
      pods *created after* the webhook reloaded. Every other IAM-tier
      service (``dsp-iam-svc``/``-org``/``-policy``/``agreement``/…) is
      injected at portal-chart apply, *before* the reload, so its
      ``hzp-iam-proxy`` sidecar bootstrap (``SERVICE_BOOTSTRAP`` - it
      registers the service's Keycloak client and writes the
      ``<svc>-client-credentials`` secret the main container mounts)
      is still mesh-mangled → the pod sticks in
      ``CreateContainerConfigError``/``CrashLoopBackOff`` forever. Once
      the spec carries the exclusion and the webhook is Available, any
      not-Ready dapp pod whose injected ``hzp-iam-proxy-init`` lacks
      ``ISTIO_SERVICE_EXCLUDE_CIDR`` is deleted so its controller
      recreates it correctly injected. Self-correcting and idempotent:
      it only ever targets *broken + mis-injected* pods, so once the
      tier is converged nothing matches and there is no churn; it also
      survives the webhook-restart race (a pod recreated too early by
      the still-terminating old webhook is simply caught again next
      pass).

    Keycloak is recycled only on a pass that changed the CM/env, so
    this never fights kc-boost (which recycles only on its own
    cpu/failureThreshold change). background=True ends with ``&``.
    """
    tmpl = (
        "( end=$(( $(date +%s) + __MAX__ )); "
        "while [ $(date +%s) -lt $end ]; do chg=0; "
        # --- (1) outbound-CIDR mesh exclusion in the injector spec ---
        "exc=$(kubectl -n __NS__ get cm __CM__ "
        "-o jsonpath='{.data.EXCLUDE_OUTBOUND_CIDR_LIST}' 2>/dev/null || echo \"\"); "
        'if [ -n "$(kubectl -n __NS__ get cm __CM__ -o name 2>/dev/null)" ] '
        '&& [ "$exc" != "__CIDRS__" ]; then '
        "kubectl -n __NS__ patch cm __CM__ --type merge "
        '-p \'{"data":{"EXCLUDE_OUTBOUND_CIDR_LIST":"__CIDRS__"}}\' >/dev/null 2>&1 '
        "&& kubectl -n __NS__ rollout restart deploy __WH__ >/dev/null 2>&1 "
        "&& { chg=1; echo '[iam-db-bypass] __CM__ exclude=__CIDRS__ + webhook reloaded'; }; fi; "
        # --- (2) Keycloak JDBC sslmode=disable (pgpool ssl=off) ---
        "pr=$(kubectl -n __NS__ get statefulset __STS__ "
        '-o jsonpath=\'{.spec.template.spec.containers[?(@.name=="keycloak")]'
        '.env[?(@.name=="KC_DB_URL_PROPERTIES")].value}\' 2>/dev/null || echo ""); '
        'if [ -n "$(kubectl -n __NS__ get statefulset __STS__ -o name 2>/dev/null)" ] '
        '&& [ "$pr" != "__PROPS__" ]; then '
        "kubectl -n __NS__ set env statefulset/__STS__ -c keycloak "
        "KC_DB_URL_PROPERTIES='__PROPS__' >/dev/null 2>&1 "
        "&& { chg=1; echo '[iam-db-bypass] __STS__ KC_DB_URL_PROPERTIES=__PROPS__'; }; fi; "
        # --- recycle Keycloak when this pass changed the CM/env ---
        'if [ "$chg" = "1" ]; then '
        "kubectl -n __NS__ delete pod __STS__-0 __STS__-1 --ignore-not-found "
        ">/dev/null 2>&1; echo '[iam-db-bypass] recycled __STS__ pods'; fi; "
        # --- self-healing: re-inject mis-injected broken IAM-tier pods ---
        # Only once the spec carries the exclusion AND the webhook is
        # Available (so the recreated pod is injected correctly). Targets
        # only not-Ready pods whose proxy-init lacks the exclusion env →
        # idempotent (none match once converged) and race-safe.
        "exc2=$(kubectl -n __NS__ get cm __CM__ "
        "-o jsonpath='{.data.EXCLUDE_OUTBOUND_CIDR_LIST}' 2>/dev/null || echo \"\"); "
        "wh=$(kubectl -n __NS__ get deploy __WH__ "
        "-o jsonpath='{.status.availableReplicas}' 2>/dev/null || echo 0); "
        'if [ "$exc2" = "__CIDRS__" ] && [ "${wh:-0}" -ge 1 ]; then '
        "for p in $(kubectl -n __NS__ get pods --no-headers 2>/dev/null "
        '| awk \'$3=="CreateContainerConfigError"||$3=="CrashLoopBackOff"{print $1}\'); do '
        'ie=$(kubectl -n __NS__ get pod "$p" '
        '-o jsonpath=\'{.spec.initContainers[?(@.name=="hzp-iam-proxy-init")]'
        '.env[?(@.name=="ISTIO_SERVICE_EXCLUDE_CIDR")].value}\' 2>/dev/null || echo ""); '
        'if [ -z "$ie" ]; then '
        'kubectl -n __NS__ delete pod "$p" --ignore-not-found --wait=false '
        '>/dev/null 2>&1; echo "[iam-db-bypass] re-inject mis-injected $p"; fi; '
        "done; fi; "
        # NOTE: Earlier this snippet had a `dapo` arm that also patched
        # cm/iam-injection-specs in dapo and recycled dapo not-Ready
        # pods. It was REMOVED after live observation showed the
        # MutatingWebhookConfiguration `dapp-hzp-iam-sidecar-injector`
        # has a namespaceSelector matching ONLY dapp - so dapo pods are
        # NOT webhook-injected (initContainers is empty on hzp-* pods).
        # The dapo recycler therefore matched EVERY transiently
        # not-Ready dapo pod (NEO's normal multi-step Init:x/y chain:
        # `Waiting for postgres/vault/scheduler/upgrade-svc...`) and
        # killed it mid-Init, preventing the chain from ever
        # converging - `helm --install --wait native-edge-orchestrator`
        # stuck in pending-install. Dapo workloads do not require this
        # mesh fix at all; do not re-add the arm.
        "sleep __INT__; done )"
    )
    snippet = (
        tmpl.replace("__MAX__", str(max_secs))
        .replace("__NS__", ns)
        .replace("__STS__", sts)
        .replace("__CM__", cm)
        .replace("__WH__", webhook)
        .replace("__CIDRS__", exclude_cidrs)
        .replace("__PROPS__", db_props)
        .replace("__INT__", str(interval))
    )
    return snippet + " &" if background else snippet


def _dapo_netpol_relax_snippet(
    ns: str = "dapo",
    max_secs: int = 14400,
    interval: int = 20,
    background: bool = True,
) -> str:
    """Persistent watcher that clears the NEO chart's dapo NetworkPolicies.

    Sibling of psa-boost/iam-db-bypass, prepended to install-upgrade.sh.
    The native-edge-orchestrator chart applies ~100 NetworkPolicies in
    ``dapo`` including a ``default-deny-all``. On this Talos/CNI cluster
    those policies block the orchestrator's own bootstrap Jobs
    (``resize-pvc-job``, ``create-hzp-nats-stream-job``,
    ``create-fileserver-auth-secret-job``, …) from reaching the
    Kubernetes API service (``10.96.0.1:443`` →
    ``dial tcp: i/o timeout``). Those jobs ``kubectl patch
    infra-status-config`` to advance the sequenced bootstrap; blocked,
    the sequence keys (``waiting_for_postgres_to_be_initialized`` …)
    are never written, so every fusion-*/fido-* service mounts a
    missing ConfigMap key and sticks in
    ``Init:CreateContainerConfigError`` - the whole orchestrator tier
    deadlocks (proven live). A one-shot delete doesn't hold: the chart
    re-applies the policies throughout its long ``helm --install``, so
    the relax must be continuous (same shape as psa-boost re-asserting
    the privileged label). Lab/test-cluster posture - NEO east/west
    isolation is intentionally traded for a working bootstrap; the
    parallel Talos cluster is non-production. Idempotent: only deletes
    when policies are present (none → no churn). Also recycles Error/
    CrashLoop bootstrap-job pods so they retry once the API is
    reachable again. background=True ends with ``&``.
    """
    tmpl = (
        "( end=$(( $(date +%s) + __MAX__ )); "
        "while [ $(date +%s) -lt $end ]; do "
        "np=$(kubectl get networkpolicy -n __NS__ --no-headers 2>/dev/null | wc -l); "
        'if [ "${np:-0}" -gt 0 ]; then '
        "kubectl delete networkpolicy --all -n __NS__ --wait=false >/dev/null 2>&1 "
        '&& echo "[dapo-np-relax] cleared $np NetworkPolicies (NEO bootstrap jobs need the k8s API)"; fi; '
        "for j in $(kubectl get pods -n __NS__ --no-headers 2>/dev/null "
        "| awk '$3==\"Error\"||$3==\"CrashLoopBackOff\"{print $1}' | grep -E 'create-|-job-'); do "
        'kubectl delete pod "$j" -n __NS__ --ignore-not-found --wait=false >/dev/null 2>&1; done; '
        "sleep __INT__; done )"
    )
    snippet = tmpl.replace("__MAX__", str(max_secs)).replace("__NS__", ns).replace("__INT__", str(interval))
    return snippet + " &" if background else snippet
