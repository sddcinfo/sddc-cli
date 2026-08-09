"""agents-poc deploy command + pre-flight Secret verification helpers."""

import json
from pathlib import Path

import click

from sddc.output import SddcError
from sddc.tools.helm import (
    helm_cmd,
    repo_add,
    repo_update,
)
from sddc.tools.kubectl import (
    apply_file,
    kubectl_cmd,
    wait_for_pods_ready,
)

from ._group import (
    DATA_DIR,
    k8s,
)

_AGENTS_POC_NAMESPACE = "agents-poc"
_AGENTS_POC_RELEASE = "investigator"
_AGENTS_POC_REQUIRED_KEYS = (
    "AGENT_INVOKE_TOKEN",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "GITHUB_PAT",
    "BMAT_MONITOR_TOKEN",
    "POSTGRES_PASSWORD",
)


def _verify_agents_poc_secrets():
    """Fail fast if the agents-investigator-credentials Secret is missing
    a required key or has it set to an empty value. Returns the list of
    missing keys.
    """
    ok, stdout, _ = kubectl_cmd(
        [
            "-n",
            _AGENTS_POC_NAMESPACE,
            "get",
            "secret",
            "agents-investigator-credentials",
            "-o",
            "json",
        ],
        timeout=10,
    )
    if not ok:
        return list(_AGENTS_POC_REQUIRED_KEYS)

    try:
        body = json.loads(stdout)
    except ValueError, TypeError:
        return list(_AGENTS_POC_REQUIRED_KEYS)

    data = body.get("data") or {}
    missing = []
    for key in _AGENTS_POC_REQUIRED_KEYS:
        value = data.get(key)
        # base64-encoded; empty string is "" too
        if not value:
            missing.append(key)
    return missing


def _verify_agents_poc_tls_secret():
    ok, _, _ = kubectl_cmd(
        [
            "-n",
            _AGENTS_POC_NAMESPACE,
            "get",
            "secret",
            "agents-investigator-tls",
        ],
        timeout=10,
    )
    return ok


def _verify_agents_poc_pull_secret():
    ok, _, _ = kubectl_cmd(
        [
            "-n",
            _AGENTS_POC_NAMESPACE,
            "get",
            "secret",
            "ghcr-pull",
        ],
        timeout=10,
    )
    return ok


@k8s.command(name="deploy-agents-poc")
@click.option(
    "--chart-dir",
    type=click.Path(exists=True, file_okay=False, resolve_path=True),
    default=str(Path.home() / "sddcinfo" / "repos" / "agents-poc" / "chart" / "investigator"),
    show_default=True,
    help="Path to the investigator Helm chart directory.",
)
@click.option(
    "--image-tag",
    default="latest",
    show_default=True,
    help="Container image tag (overrides chart default).",
)
@click.option(
    "--enable-postgres/--no-postgres",
    default=False,
    show_default=True,
    help="Enable the bundled Bitnami Postgres dep (Phase 2 onwards).",
)
@click.option(
    "--enable-external-tools/--no-external-tools",
    default=False,
    show_default=True,
    help="Open Cilium egress to vLLM, GitHub API, monitoring (Phase 3a onwards).",
)
@click.pass_context
def deploy_agents_poc(ctx, chart_dir, image_tag, enable_postgres, enable_external_tools):
    """Deploy the findings-investigator agent (agents-poc namespace).

    Pre-requisites (failure here is informational, not fatal):

      - agents-investigator-credentials Secret created with all required keys
      - agents-investigator-tls Secret created (internal-PKI cert for agents.sddc.info)
      - ghcr-pull Secret created for GHCR image pulls
    """
    click.echo(f"--- Deploying agents-poc / {_AGENTS_POC_RELEASE} ---")

    namespace_manifest = DATA_DIR / "agents-poc-namespace.yml"
    if not namespace_manifest.exists():
        raise SddcError(f"Missing namespace manifest at {namespace_manifest}")
    apply_file(namespace_manifest)
    click.echo(f"Namespace {_AGENTS_POC_NAMESPACE} ready")

    chart_path = Path(chart_dir)
    if not (chart_path / "Chart.yaml").is_file():
        raise SddcError(f"No Chart.yaml found at {chart_path}")

    missing_creds = _verify_agents_poc_secrets()
    if missing_creds:
        raise SddcError(
            "Required Secret keys missing or empty in "
            f"{_AGENTS_POC_NAMESPACE}/agents-investigator-credentials: "
            + ", ".join(missing_creds)
            + ". See the agents-poc/README.md for the create-secret recipe."
        )

    if not _verify_agents_poc_tls_secret():
        raise SddcError(
            f"Missing Secret {_AGENTS_POC_NAMESPACE}/agents-investigator-tls. "
            "Issue a internal-PKI cert for agents.sddc.info and create the tls Secret."
        )

    if not _verify_agents_poc_pull_secret():
        raise SddcError(
            f"Missing Secret {_AGENTS_POC_NAMESPACE}/ghcr-pull. "
            "Create a docker-registry Secret for ghcr.io image pulls."
        )

    click.echo("Pre-flight Secret checks passed")

    repo_add("bitnami", "https://charts.bitnami.com/bitnami")
    repo_update()

    click.echo("Resolving chart dependencies...")
    ok, _, stderr = helm_cmd(
        ["dependency", "update", str(chart_path)],
        timeout=120,
    )
    if not ok:
        raise SddcError(f"helm dependency update failed: {stderr.strip()}")

    helm_args = [
        "upgrade",
        "--install",
        _AGENTS_POC_RELEASE,
        str(chart_path),
        "--namespace",
        _AGENTS_POC_NAMESPACE,
        "--set",
        f"image.tag={image_tag}",
        "--set",
        f"postgresql.enabled={'true' if enable_postgres else 'false'}",
        "--set",
        f"ciliumNetworkPolicy.egress.enableExternalTools={'true' if enable_external_tools else 'false'}",
        "--wait",
        "--timeout",
        "5m",
    ]
    click.echo(f"Running: helm {' '.join(helm_args)}")
    ok, _, stderr = helm_cmd(helm_args, timeout=600)
    if not ok:
        raise SddcError(f"helm upgrade --install failed: {stderr.strip()}")

    click.echo("Helm release applied; waiting for pods...")
    if not wait_for_pods_ready(_AGENTS_POC_NAMESPACE, timeout=300):
        click.echo("WARNING: pods not all Ready within 300 s")

    ok, stdout, _ = kubectl_cmd(
        ["-n", _AGENTS_POC_NAMESPACE, "get", "all", "-l", f"app.kubernetes.io/instance={_AGENTS_POC_RELEASE}"],
        timeout=15,
    )
    if ok:
        click.echo("\nDeployed resources:")
        click.echo(stdout)

    click.echo(
        "\nDone. Verify ingress:\n"
        "  curl -i https://agents.sddc.info/healthz\n"
        "  curl -i -X POST https://agents.sddc.info/investigate -d '{}'   # expect 401\n"
        "  curl -i -X POST -H 'Authorization: Bearer $TOKEN' \\\n"
        "       https://agents.sddc.info/investigate \\\n"
        "       -H 'content-type: application/json' \\\n"
        '       -d \'{"thread_id":"abcdefgh","finding_id":"f1"}\''
    )
