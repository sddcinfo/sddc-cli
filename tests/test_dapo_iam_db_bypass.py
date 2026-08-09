"""Hermetic tests for the Keycloak↔DB IAM-mesh bypass watcher.

DAP's hzp-iam-proxy is an HTTP-only mTLS proxy and its injected
iptables REDIRECT (ISTIO_SERVICE_CIDR=*) captures Keycloak's raw
PostgreSQL outbound, which the HTTP proxy cannot tunnel → Keycloak
EOFException crash-loop → IAM tier + portal install deadlock. The fix
excludes the pod+service CIDRs from the redirect (via the injector
spec's EXCLUDE_OUTBOUND_CIDR_LIST + a webhook reload) and forces JDBC
sslmode=disable (pgpool ships ssl=off), so Keycloak's DB path is
direct+plaintext - the proven-good path.
"""

from __future__ import annotations

import sddc.cli  # noqa: F401  (resolves command registration, repo convention)
from sddc.commands.dapo import _iam_db_bypass_snippet

CIDRS = "10.244.0.0/16,10.96.0.0/12"


def test_excludes_cidrs_in_injector_spec_and_reloads_webhook() -> None:
    s = _iam_db_bypass_snippet(exclude_cidrs=CIDRS)
    assert "get cm iam-injection-specs" in s
    assert '"EXCLUDE_OUTBOUND_CIDR_LIST":"10.244.0.0/16,10.96.0.0/12"' in s
    # webhook caches the spec at its own start → must be restarted
    assert "rollout restart deploy hzp-iam-webhook" in s


def test_sets_keycloak_jdbc_sslmode_disable() -> None:
    s = _iam_db_bypass_snippet(exclude_cidrs=CIDRS)
    assert "set env statefulset/dsp-iam-login-svc -c keycloak" in s
    assert "KC_DB_URL_PROPERTIES='?sslmode=disable'" in s


def test_idempotent_acts_only_when_off_target() -> None:
    s = _iam_db_bypass_snippet(exclude_cidrs=CIDRS)
    # CIDR exclusion: only patch when the live value differs
    assert '[ "$exc" != "10.244.0.0/16,10.96.0.0/12" ]' in s
    # sslmode: only set env when the live value differs
    assert '[ "$pr" != "?sslmode=disable" ]' in s
    # CM/STS existence guarded so a not-yet-created object isn't churned
    assert "get cm iam-injection-specs -o name" in s
    assert "get statefulset dsp-iam-login-svc -o name" in s


def test_recycles_keycloak_only_on_a_changing_pass() -> None:
    s = _iam_db_bypass_snippet(exclude_cidrs=CIDRS)
    assert "chg=0" in s
    assert 'if [ "$chg" = "1" ]; then' in s
    assert "delete pod dsp-iam-login-svc-0 dsp-iam-login-svc-1 --ignore-not-found" in s


def test_self_healing_reinjects_misinjected_broken_pods() -> None:
    s = _iam_db_bypass_snippet(exclude_cidrs=CIDRS)
    # gated on the spec carrying the exclusion AND webhook Available
    assert '[ "$exc2" = "10.244.0.0/16,10.96.0.0/12" ]' in s
    assert "get deploy hzp-iam-webhook" in s
    assert '[ "${wh:-0}" -ge 1 ]' in s
    # only broken pods
    assert '$3=="CreateContainerConfigError"||$3=="CrashLoopBackOff"' in s
    # only those whose proxy-init lacks the exclusion env (idempotent)
    assert "ISTIO_SERVICE_EXCLUDE_CIDR" in s
    assert 'if [ -z "$ie" ]; then' in s
    assert 'delete pod "$p" --ignore-not-found --wait=false' in s


def test_does_NOT_touch_dapo_namespace() -> None:
    # Dapo's MutatingWebhookConfiguration nsSelector matches dapp ONLY,
    # so dapo pods are not webhook-injected (no hzp-iam-proxy-init).
    # A dapo recycler would match every transient Init:x/y NEO pod
    # (postgres/vault/scheduler/upgrade-svc wait chain) and kill it
    # mid-Init, preventing convergence. Locked off here.
    s = _iam_db_bypass_snippet(exclude_cidrs=CIDRS)
    assert "-n dapo " not in s
    assert "__DAPO__" not in s


def test_wall_clock_bounded_not_fixed_iteration() -> None:
    s = _iam_db_bypass_snippet(exclude_cidrs=CIDRS)
    assert "seq 1 " not in s
    assert "end=$(( $(date +%s) + 14400 ))" in s
    assert "while [ $(date +%s) -lt $end ]" in s


def test_background_flag() -> None:
    assert _iam_db_bypass_snippet(exclude_cidrs=CIDRS, background=True).rstrip().endswith("&")
    assert not _iam_db_bypass_snippet(exclude_cidrs=CIDRS, background=False).rstrip().endswith("&")


def test_params_propagate() -> None:
    s = _iam_db_bypass_snippet(
        exclude_cidrs="172.16.0.0/12",
        ns="iam",
        sts="kc",
        cm="inj-spec",
        webhook="wh",
        db_props="?sslmode=require",
        interval=9,
    )
    assert "172.16.0.0/12" in s
    assert "get cm inj-spec" in s
    assert "rollout restart deploy wh" in s
    assert "set env statefulset/kc -c keycloak" in s
    assert "KC_DB_URL_PROPERTIES='?sslmode=require'" in s
    assert "-n iam " in s
    assert "kc-0 kc-1" in s
    assert "sleep 9" in s
