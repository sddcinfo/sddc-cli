"""mtls-pki + etcd-pki.

mtls-pki: generate (once) the cross-cluster observability CA + server +
client keypair and persist the PEMs into the age store - the wipe-safe
trust-distribution channel. etcd-pki: derive a Prometheus etcd client
cert from the per-cluster Talos secrets bundle (already produced by
`sddc talos generate-configs`) and write it as a k8s secret - no
plaintext etcd metrics port, no manual cert copy.
"""

from __future__ import annotations

import base64
import subprocess
import tempfile
from pathlib import Path

import click
import yaml  # type: ignore[import-untyped]

from sddc.config import list_clusters, load_cluster_config
from sddc.creds import get_credential, set_credentials
from sddc.output import SddcError
from sddc.tools.talosctl import cluster_secrets_file

from ._core import MON_NS, apply_secret_from_pems, ensure_monitoring_ns, gen_mtls_pki
from ._group import _cluster_arg, _get_cluster, _kc, monitoring

_MTLS_KEYS = (
    "OBS_MTLS_CA",
    "OBS_MTLS_SERVER_CRT",
    "OBS_MTLS_SERVER_KEY",
    "OBS_MTLS_CLIENT_CRT",
    "OBS_MTLS_CLIENT_KEY",
)


def _resolve_remote_prom_host() -> str:
    """First observability.remote_prom.host across all clusters."""
    for name in list_clusters():
        cfg = load_cluster_config(cluster=name)
        host = (cfg.get("observability", {}) or {}).get("remote_prom", {}).get("host")
        if host:
            return host
    return "prometheus-dap-staging.sddc.info"


@monitoring.command(name="mtls-pki")
@click.option("--rotate", is_flag=True, help="Regenerate even if PEMs already exist in the age store.")
@click.pass_context
def mtls_pki(ctx, rotate):
    """Generate/reuse the cross-cluster observability mTLS PKI (age store).

    Idempotent: a no-op when all five OBS_MTLS_* keys are present and
    --rotate is not given. Cluster-independent - run once; both the
    dap-staging ingress and the lab-current Grafana datasource consume
    the same age-store material so a rebuild re-derives identical trust.
    """
    have_all = all(get_credential(k) for k in _MTLS_KEYS)
    if have_all and not rotate:
        click.echo("Observability mTLS PKI already present in the age store (use --rotate to roll)")
        return

    san = _resolve_remote_prom_host()
    click.echo(f"Generating observability mTLS PKI (server SAN: {san})...")
    pems = gen_mtls_pki(san)
    set_credentials(
        {
            "OBS_MTLS_CA": pems["ca_crt"],
            "OBS_MTLS_SERVER_CRT": pems["server_crt"],
            "OBS_MTLS_SERVER_KEY": pems["server_key"],
            "OBS_MTLS_CLIENT_CRT": pems["client_crt"],
            "OBS_MTLS_CLIENT_KEY": pems["client_key"],
        }
    )
    click.echo("Observability mTLS CA + server + client PEMs written to the age store")


def _etcd_ca_from_bundle(cluster: str | None) -> tuple[str, str]:
    """Return (etcd_ca_crt_pem, etcd_ca_key_pem) from the Talos secrets bundle."""
    sf = cluster_secrets_file(cluster)
    if not sf.exists():
        raise SddcError(
            f"Talos secrets bundle not found at {sf} - run "
            f"`sddc talos{'' if not cluster else ' --cluster ' + cluster} generate-configs` first."
        )
    data = yaml.safe_load(sf.read_text()) or {}
    etcd = (data.get("certs") or {}).get("etcd") or {}
    crt_b64, key_b64 = etcd.get("crt"), etcd.get("key")
    if not crt_b64 or not key_b64:
        raise SddcError(f"etcd CA not found under certs.etcd in {sf}")
    return base64.b64decode(crt_b64).decode(), base64.b64decode(key_b64).decode()


def _sign_etcd_client(ca_crt: str, ca_key: str) -> tuple[str, str]:
    """openssl-sign a clientAuth cert with the etcd CA. Returns (crt, key)."""
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        (d / "ca.crt").write_text(ca_crt)
        (d / "ca.key").write_text(ca_key)

        def run(args):
            r = subprocess.run(args, capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                raise SddcError(f"openssl {' '.join(args[1:])} failed: {r.stderr.strip()}")

        run(["openssl", "genrsa", "-out", str(d / "c.key"), "2048"])
        run(
            [
                "openssl",
                "req",
                "-new",
                "-key",
                str(d / "c.key"),
                "-out",
                str(d / "c.csr"),
                "-subj",
                "/O=system:masters/CN=kube-etcd-healthcheck-client",
            ]
        )
        (d / "c.ext").write_text("extendedKeyUsage=clientAuth\n")
        run(
            [
                "openssl",
                "x509",
                "-req",
                "-in",
                str(d / "c.csr"),
                "-CA",
                str(d / "ca.crt"),
                "-CAkey",
                str(d / "ca.key"),
                "-CAcreateserial",
                "-out",
                str(d / "c.crt"),
                "-days",
                "825",
                "-sha256",
                "-extfile",
                str(d / "c.ext"),
            ]
        )
        return (d / "c.crt").read_text(), (d / "c.key").read_text()


def _self_signed_etcd_ca() -> tuple[str, str]:
    """Throwaway self-signed CA (used only when the real Talos etcd CA
    is unavailable). The secret must still exist with valid PEM so the
    Prometheus pod's secret-volume mount never bricks - etcd scraping is
    simply degraded (target down) until a real CA is wired in."""
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)

        def run(args):
            r = subprocess.run(args, capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                raise SddcError(f"openssl {' '.join(args[1:])} failed: {r.stderr.strip()}")

        run(["openssl", "genrsa", "-out", str(d / "ca.key"), "2048"])
        run(
            [
                "openssl",
                "req",
                "-x509",
                "-new",
                "-nodes",
                "-key",
                str(d / "ca.key"),
                "-sha256",
                "-days",
                "825",
                "-out",
                str(d / "ca.crt"),
                "-subj",
                "/CN=sddc-etcd-placeholder-ca",
            ]
        )
        return (d / "ca.crt").read_text(), (d / "ca.key").read_text()


@monitoring.command(name="etcd-pki")
@click.pass_context
def etcd_pki(ctx):
    """Materialise the Prometheus etcd client cert secret (idempotent).

    Ensures the `monitoring` namespace first (so it is safe to run
    BEFORE deploy-stack - which it must, since the stack mounts this
    secret into Prometheus). Derives a clientAuth cert from the
    per-cluster Talos etcd CA; if the Talos secrets bundle is absent it
    falls back to a self-signed placeholder so the secret ALWAYS exists
    and Prometheus can never brick - etcd metrics are then degraded
    (target down) until the real CA is wired in, with a loud warning.
    """
    cl = _cluster_arg(ctx)
    kc = _kc(ctx)
    click.echo(f"--- etcd-pki for cluster {_get_cluster(ctx) or '(default/lab-current)'} ---")
    ensure_monitoring_ns(kc)
    degraded = False
    try:
        ca_crt, ca_key = _etcd_ca_from_bundle(cl)
    except SddcError as e:
        degraded = True
        click.echo(
            "WARNING: real Talos etcd CA unavailable "
            f"({str(e).splitlines()[0]}). Creating a PLACEHOLDER "
            "kube-etcd-client-certs secret so Prometheus does not brick; "
            "etcd metrics will be DOWN until you provide the Talos "
            "secrets bundle (sddc talos generate-configs) and re-run "
            "`sddc monitoring etcd-pki`."
        )
        ca_crt, ca_key = _self_signed_etcd_ca()
    client_crt, client_key = _sign_etcd_client(ca_crt, ca_key)
    ok, stderr = apply_secret_from_pems(
        "kube-etcd-client-certs",
        MON_NS,
        {
            "ca.crt": ca_crt,
            "healthcheck-client.crt": client_crt,
            "healthcheck-client.key": client_key,
        },
        kc=kc,
    )
    if not ok:
        raise SddcError(f"Failed to apply kube-etcd-client-certs secret: {stderr.strip()}")
    if degraded:
        click.echo("kube-etcd-client-certs secret applied (PLACEHOLDER - etcd scrape degraded)")
    else:
        click.echo("kube-etcd-client-certs secret applied (etcd metrics scrape over mTLS)")
