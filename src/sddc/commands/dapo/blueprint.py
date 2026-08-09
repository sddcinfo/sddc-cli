"""sddc dapo blueprint - upload, deploy, execute DAP blueprints.

Codified workflow for driving the DAP orchestrator's ``/api/v3.1/*``
REST API with the customer-org admin client minted by
``sddc dapo bootstrap-customer-admin-client``. Replaces the curl
recipes in ``blueprints/catalog/*/README.md``.

Auth contract (see ``memory/project_dap_path_d_admin_client.md``):

- Bearer tokens are minted via the portal's ``/api/v1/oidc/token``
  ``client_credentials`` grant with ``org_id`` set to the customer
  realm (``DAPO_API_ORG_ID``).
- Bearer tokens MUST be sent to the orchestrator as
  ``Cookie: session.id=<jwt>``, NOT ``Authorization: Bearer <jwt>``.
  Orchestrator session-svc base64-decodes the raw Authorization
  header value and trips at the space inside ``Bearer ``.
- The plaintext client_secret returned by generate-secret contains
  ``+`` / ``/`` / ``=``; the token mint must URL-encode the body.

Secrets handling:

- API client credentials never appear in argv. ``httpx`` carries them
  in the request body, not on the command line, so ``/proc/<pid>/cmdline``
  is clean.
- BMC passwords (and any other per-deployment secrets) MUST land in
  the DAP Secret store via ``_upsert_secret`` and be referenced from
  blueprints via ``{ get_secret: ... }``. Passing them as deployment
  inputs would persist them in postgres unencrypted.
- ``_redact_runtime_properties`` masks anything that looks like a
  secret before stdout, so a stray ``bmc_password`` runtime property
  cannot leak to scrollback.

Commands:

    sddc dapo blueprint upload      - tar a directory + PUT it
    sddc dapo blueprint deploy      - create a deployment + run install
    sddc dapo blueprint onboard-bmc - one-shot Supermicro Redfish onboard

Each command is idempotent. Upload short-circuits if a blueprint with
the given id already exists; deploy reuses an existing deployment of
the same id and triggers a fresh execution.
"""

from __future__ import annotations

import json
import tarfile
import tempfile
import time
from pathlib import Path

import click
import httpx

from sddc.config import load_cluster_config
from sddc.creds import get_credential
from sddc.output import SddcError

from ._core import DEFAULT_DAP_CLUSTER

# Polling cadence for execution status. Reads against /api/v3.1/executions
# are cheap; the install workflow runs the Ansible playbook which can
# take 30-60s against a healthy BMC, longer if the runner has to pull
# the community.general collection on first use. The first install of
# a deployment provisions a fresh ansible venv + ansible-core + the
# galaxy collection inside an mgmtworker tmp dir; on a cold runner this
# routinely takes 8-15 minutes (measured against console-node1 on
# 2026-05-20 was ~16m end-to-end). Subsequent runs reuse the venv and
# finish in 30-90s.
EXEC_POLL_SECONDS = 5
EXEC_POLL_MAX_SECONDS = 1800

# Local path to the bundled Supermicro Redfish blueprint. Resolves via
# the monorepo root (the file is checked into blueprints/catalog/...
# at the top of the repo, so walk up from this file to the first dir
# containing a ``blueprints/catalog`` subtree).
BLUEPRINT_REPO_REL = "blueprints/catalog/supermicro-redfish/1.0.0"
SUPERMICRO_BLUEPRINT_ID = "supermicro-redfish"
SUPERMICRO_MAIN_FILE = "service-template.yaml"


def _repo_root() -> Path:
    """Walk up from this module until ``blueprints/catalog`` is found."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "blueprints" / "catalog").is_dir():
            return parent
    raise SddcError(
        f"could not locate blueprints/catalog above {here}; is the sddc-cli installed inside the sddcinfo monorepo?"
    )


def _mint_bearer(
    portal_url: str,
    client_id: str,
    client_secret: str,
    org_id: str,
    *,
    insecure: bool = True,
    timeout: float = 30.0,
) -> str:
    """Exchange client_credentials for a customer-org Bearer JWT."""
    with httpx.Client(verify=not insecure, timeout=timeout) as cx:
        r = cx.post(
            f"{portal_url}/api/v1/oidc/token",
            data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret,
                "org_id": org_id,
            },
        )
        if r.status_code != 200:
            raise SddcError(f"token mint failed: HTTP {r.status_code} {r.text[:300]}")
        token = r.json().get("access_token")
        if not token:
            raise SddcError(f"no access_token in mint response: {r.text[:300]}")
        return token


def _orch_client(orch_url: str, token: str, *, insecure: bool = True, timeout: float = 60.0) -> httpx.Client:
    """httpx.Client preconfigured with session.id cookie auth.

    The DAP orchestrator's session-svc base64-decodes Authorization
    header values and trips at the space inside ``Bearer ``. The cookie
    path is the only working channel.
    """
    return httpx.Client(
        base_url=orch_url,
        cookies={"session.id": token},
        headers={"Accept": "application/json"},
        verify=not insecure,
        timeout=timeout,
    )


def _tar_blueprint(src_dir: Path) -> Path:
    """Tar+gzip a blueprint dir to a temp file; return its path.

    The tar is rooted at *src_dir's name* so the orchestrator extracts
    into a top-level directory that matches the blueprint id. The
    DAP blueprint engine expects this convention; flat tars fail with
    "main blueprint file not found".
    """
    if not src_dir.is_dir():
        raise SddcError(f"blueprint source dir {src_dir} does not exist")
    tmp = tempfile.NamedTemporaryFile(prefix=f"{src_dir.name}-", suffix=".tar.gz", delete=False)
    tmp.close()
    with tarfile.open(tmp.name, "w:gz") as tf:
        tf.add(src_dir, arcname=src_dir.name)
    return Path(tmp.name)


def _blueprint_exists(cx: httpx.Client, blueprint_id: str) -> bool:
    """Return True iff a blueprint with this id is already uploaded."""
    r = cx.get(f"/api/v3.1/blueprints/{blueprint_id}")
    if r.status_code == 200:
        return True
    if r.status_code == 404:
        return False
    raise SddcError(f"blueprint check failed: HTTP {r.status_code} {r.text[:300]}")


def _upload_blueprint(
    cx: httpx.Client,
    blueprint_id: str,
    tar_path: Path,
    main_file_name: str,
) -> dict:
    """PUT the blueprint tar to the orchestrator.

    The DAP blueprint upload endpoint requires a
    ``multipart/form-data`` body with two parts:

      params=<JSON application/json>   {"application_file_name": ...,
                                         "visibility": "tenant"}
      blueprint_archive=<tar.gz octet-stream>

    Anything else 422s with ``Validation error on field: params``
    (params missing) or 400s with ``Either blueprint revision archive
    as a request body...`` (params present but no archive part).
    Field name MUST be ``blueprint_archive`` - ``archive``/``file``/
    ``resource`` all 400 with the same archive-missing error.
    """
    params_payload = json.dumps(
        {
            "application_file_name": main_file_name,
            "visibility": "tenant",
        }
    )
    with open(tar_path, "rb") as fh:
        archive_bytes = fh.read()
    files = [
        ("params", (None, params_payload, "application/json")),
        ("blueprint_archive", (tar_path.name, archive_bytes, "application/octet-stream")),
    ]
    r = cx.put(
        f"/api/v3.1/blueprints/{blueprint_id}",
        files=files,
    )
    if r.status_code not in (200, 201):
        raise SddcError(f"blueprint upload failed: HTTP {r.status_code} {r.text[:400]}")
    return r.json()


def _wait_blueprint_uploaded(
    cx: httpx.Client,
    blueprint_id: str,
    *,
    timeout: float = 300.0,
) -> dict:
    """Poll /api/v3.1/blueprints/<id> until state=uploaded.

    Uploaded blueprints traverse: ``pending`` -> ``uploading`` ->
    ``parsing`` -> ``uploaded`` (or ``failed_uploading``). The PUT
    returns immediately with state=pending; parsing happens
    asynchronously and can take 5-30s for blueprints with imports.
    """
    deadline = time.time() + timeout
    last_state = None
    while time.time() < deadline:
        r = cx.get(f"/api/v3.1/blueprints/{blueprint_id}")
        if r.status_code == 200:
            body = r.json()
            state = body.get("state")
            if state == "uploaded":
                return body
            if state in ("failed_uploading", "invalid"):
                raise SddcError(
                    f"blueprint upload failed: state={state} "
                    f"error={body.get('error') or body.get('error_traceback') or '<unknown>'}"
                )
            last_state = state
        time.sleep(EXEC_POLL_SECONDS)
    raise SddcError(
        f"blueprint {blueprint_id} did not reach state=uploaded within {timeout}s (last state={last_state!r})"
    )


def _create_deployment(
    cx: httpx.Client,
    deployment_id: str,
    blueprint_id: str,
    inputs: dict,
) -> dict:
    """PUT /api/v3.1/deployments/<id>; returns the created deployment."""
    r = cx.put(
        f"/api/v3.1/deployments/{deployment_id}",
        json={
            "blueprint_id": blueprint_id,
            "inputs": inputs,
            "visibility": "tenant",
        },
    )
    if r.status_code not in (200, 201):
        raise SddcError(f"create deployment failed: HTTP {r.status_code} {r.text[:400]}")
    return r.json()


def _deployment_exists(cx: httpx.Client, deployment_id: str) -> bool:
    r = cx.get(f"/api/v3.1/deployments/{deployment_id}")
    if r.status_code == 200:
        return True
    if r.status_code == 404:
        return False
    raise SddcError(f"deployment check failed: HTTP {r.status_code} {r.text[:300]}")


def _wait_deployment_created(
    cx: httpx.Client,
    deployment_id: str,
    *,
    timeout: float = 300.0,
) -> None:
    """Wait for the implicit create_dep_env workflow to finish.

    The DAP orchestrator kicks off a create_deployment_environment
    workflow automatically when PUT /deployments returns. Subsequent
    ``execute(install)`` calls fail with 409 if create_dep_env is
    still running; this helper polls until the env is in place.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = cx.get(
            "/api/v3.1/executions",
            params={
                "deployment_id": deployment_id,
                "workflow_id": "create_deployment_environment",
                "_sort": "-created_at",
                "_size": 1,
            },
        )
        if r.status_code != 200:
            time.sleep(EXEC_POLL_SECONDS)
            continue
        items = r.json().get("items", [])
        if items:
            status = items[0].get("status")
            if status == "terminated":
                return
            if status in ("failed", "cancelled"):
                raise SddcError(
                    f"create_deployment_environment ended in {status}: "
                    f"{items[0].get('error_message') or '<no message>'}"
                )
        time.sleep(EXEC_POLL_SECONDS)
    raise SddcError(f"create_deployment_environment for {deployment_id} did not terminate within {timeout}s")


def _upsert_secret(cx: httpx.Client, key: str, value: str, *, visibility: str = "tenant") -> dict:
    """Create-or-update a DAP Secret.

    The DAP orchestrator stores secret values encrypted server-side
    and blueprints reference them via the ``{ get_secret: <key> }``
    intrinsic at deployment-evaluation time. The deployment record
    holds only the key name, NOT the secret value - so deployment
    inputs are safe to inspect via the REST API or postgres dumps.
    This is the only correct channel for BMC passwords / API keys /
    private TLS material that a blueprint needs.

    Idempotent: PUT (update_if_exists=true) so re-running this with
    the same value is a no-op and re-running with a new value rotates
    it. ``is_hidden_value: true`` means even the REST API returns the
    key name only, never the plaintext value.
    """
    # `PUT /api/v3.1/secrets/<key>` creates-or-updates. `update_if_exists`
    # in the body makes the second call succeed instead of 409'ing.
    r = cx.put(
        f"/api/v3.1/secrets/{key}",
        json={
            "value": value,
            "visibility": visibility,
            "update_if_exists": True,
            "is_hidden_value": True,
        },
    )
    if r.status_code not in (200, 201):
        raise SddcError(f"upsert secret {key!r} failed: HTTP {r.status_code} {r.text[:300]}")
    return r.json()


def _execute_workflow(
    cx: httpx.Client,
    deployment_id: str,
    workflow_id: str,
    parameters: dict | None = None,
    *,
    force: bool = False,
) -> dict:
    """POST /api/v3.1/executions; returns the execution record."""
    body: dict = {
        "deployment_id": deployment_id,
        "workflow_id": workflow_id,
        "force": force,
    }
    if parameters is not None:
        body["parameters"] = parameters
    r = cx.post("/api/v3.1/executions", json=body)
    if r.status_code not in (200, 201):
        raise SddcError(f"start workflow failed: HTTP {r.status_code} {r.text[:400]}")
    return r.json()


def _wait_execution(
    cx: httpx.Client,
    execution_id: str,
    *,
    timeout: float = EXEC_POLL_MAX_SECONDS,
) -> dict:
    """Poll an execution until terminated/failed/cancelled."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = cx.get(f"/api/v3.1/executions/{execution_id}")
        if r.status_code != 200:
            raise SddcError(f"execution status check failed: HTTP {r.status_code} {r.text[:300]}")
        body = r.json()
        status = body.get("status")
        if status == "terminated":
            return body
        if status in ("failed", "cancelled"):
            raise SddcError(
                f"execution {execution_id} ended in {status}: {body.get('error_message') or '<no message>'}"
            )
        time.sleep(EXEC_POLL_SECONDS)
    raise SddcError(f"execution {execution_id} did not terminate within {timeout}s")


# Substring match keys that should never appear in CLI stdout. DAP
# already redacts `sensitive_keys` in its execution logs but the
# runtime_properties REST surface returns raw values. Defence-in-depth:
# redact at the CLI layer too before printing.
_REDACT_KEY_HINTS = (
    "password",
    "secret",
    "token",
    "key",
    "credential",
    "bmc_password",
    "client_secret",
    "api_key",
    "private_key",
)


def _redact_runtime_properties(obj):
    """Walk a runtime_properties dict and redact any value whose key
    looks like a secret. Tuples/lists are walked recursively. Non-dict
    values at the root pass through unchanged.
    """
    if isinstance(obj, dict):
        out: dict = {}
        for k, v in obj.items():
            lk = str(k).lower()
            if any(h in lk for h in _REDACT_KEY_HINTS):
                out[k] = "<redacted>"
            else:
                out[k] = _redact_runtime_properties(v)
        return out
    if isinstance(obj, list):
        return [_redact_runtime_properties(x) for x in obj]
    return obj


def _fetch_runtime_properties(
    cx: httpx.Client,
    deployment_id: str,
) -> list[dict]:
    """Return node-instance runtime_properties for the deployment."""
    r = cx.get(
        "/api/v3.1/node-instances",
        params={"deployment_id": deployment_id, "_size": 100},
    )
    if r.status_code != 200:
        raise SddcError(f"node-instances fetch failed: HTTP {r.status_code} {r.text[:300]}")
    return r.json().get("items", [])


def _load_dap_endpoints(cluster: str) -> tuple[str, str]:
    """Return ``(portal_url, orchestrator_url)`` for the named cluster."""
    config = load_cluster_config(cluster=cluster)
    domain = config.get("cluster", {}).get("domain", "sddc.info")
    return (
        f"https://dap-portal.{domain}",
        f"https://dap-orchestrator.{domain}",
    )


def _require_api_creds() -> tuple[str, str, str]:
    """Pull DAPO_API_CLIENT_ID/SECRET/ORG_ID from the age store."""
    cid = get_credential("DAPO_API_CLIENT_ID")
    csec = get_credential("DAPO_API_CLIENT_SECRET")
    org = get_credential("DAPO_API_ORG_ID")
    missing = [
        n
        for n, v in (
            ("DAPO_API_CLIENT_ID", cid),
            ("DAPO_API_CLIENT_SECRET", csec),
            ("DAPO_API_ORG_ID", org),
        )
        if not v
    ]
    if missing:
        raise SddcError(
            f"missing age-store creds: {', '.join(missing)}. Run `sddc dapo bootstrap-customer-admin-client` first."
        )
    return cid, csec, org


def register(dapo_group: click.Group) -> None:
    """Attach the ``sddc dapo blueprint`` group + subcommands."""

    @dapo_group.group()
    def blueprint() -> None:
        """Upload, deploy, and execute Cloudify blueprints."""

    @blueprint.command("upload")
    @click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
    @click.option("--blueprint-id", default=SUPERMICRO_BLUEPRINT_ID, show_default=True)
    @click.option(
        "--source",
        "source_dir",
        type=click.Path(file_okay=False),
        default=None,
        help="Path to the blueprint dir (defaults to the bundled supermicro-redfish/1.0.0).",
    )
    @click.option("--main-file", "main_file", default=SUPERMICRO_MAIN_FILE, show_default=True)
    @click.option("--insecure/--secure", default=True)
    @click.option("--force", is_flag=True, help="Re-upload even if a blueprint of this id exists.")
    def upload(
        cluster: str, blueprint_id: str, source_dir: str | None, main_file: str, insecure: bool, force: bool
    ) -> None:
        """Tar a blueprint dir and PUT it to the orchestrator."""
        portal_url, orch_url = _load_dap_endpoints(cluster)
        cid, csec, org = _require_api_creds()

        src = Path(source_dir) if source_dir else _repo_root() / BLUEPRINT_REPO_REL
        token = _mint_bearer(portal_url, cid, csec, org, insecure=insecure)

        with _orch_client(orch_url, token, insecure=insecure) as cx:
            if _blueprint_exists(cx, blueprint_id) and not force:
                click.echo(f"blueprint '{blueprint_id}' already uploaded (pass --force to re-upload)")
                return
            if force and _blueprint_exists(cx, blueprint_id):
                # Cloudify Manager's PUT semantics overwrite an existing
                # blueprint of the same id only if no deployment uses
                # it; otherwise the PUT 409s with a message naming the
                # blocking deployment. Surface that clearly instead of
                # masking it with a forced delete.
                pass

            tar_path = _tar_blueprint(src)
            try:
                click.echo(f"uploading {src} -> {orch_url}/api/v3.1/blueprints/{blueprint_id}")
                _upload_blueprint(cx, blueprint_id, tar_path, main_file)
                body = _wait_blueprint_uploaded(cx, blueprint_id)
                click.echo(f"uploaded: state={body.get('state')} main_file_name={body.get('main_file_name')}")
            finally:
                tar_path.unlink(missing_ok=True)

    @blueprint.command("deploy")
    @click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
    @click.option("--blueprint-id", default=SUPERMICRO_BLUEPRINT_ID, show_default=True)
    @click.option("--deployment-id", required=True, help="Deployment id (e.g. console-node1).")
    @click.option(
        "--inputs",
        "inputs_json",
        default="{}",
        help="JSON object of input overrides. Merged on top of the blueprint defaults.",
    )
    @click.option(
        "--inputs-file",
        type=click.Path(exists=True, dir_okay=False),
        default=None,
        help="Path to a JSON file with input overrides.",
    )
    @click.option("--workflow", default="install", show_default=True)
    @click.option("--insecure/--secure", default=True)
    def deploy(
        cluster: str,
        blueprint_id: str,
        deployment_id: str,
        inputs_json: str,
        inputs_file: str | None,
        workflow: str,
        insecure: bool,
    ) -> None:
        """Create a deployment + run a workflow against it."""
        portal_url, orch_url = _load_dap_endpoints(cluster)
        cid, csec, org = _require_api_creds()

        inputs: dict = json.loads(inputs_json)
        if inputs_file:
            with open(inputs_file) as fh:
                inputs.update(json.load(fh))

        token = _mint_bearer(portal_url, cid, csec, org, insecure=insecure)
        with _orch_client(orch_url, token, insecure=insecure) as cx:
            if not _deployment_exists(cx, deployment_id):
                click.echo(f"creating deployment {deployment_id} from {blueprint_id}")
                _create_deployment(cx, deployment_id, blueprint_id, inputs)
                _wait_deployment_created(cx, deployment_id)
            else:
                click.echo(f"deployment {deployment_id} already exists; running '{workflow}' against it")

            click.echo(f"starting workflow '{workflow}'")
            exe = _execute_workflow(cx, deployment_id, workflow)
            exe_id = exe["id"]
            click.echo(f"execution {exe_id} started; polling...")
            result = _wait_execution(cx, exe_id)
            click.echo(f"execution {exe_id} terminated: {result.get('status')}")

            # Surface the captured runtime properties from the
            # supermicro_bmc node so the operator can see Redfish facts
            # without an extra REST call.
            nodes = _fetch_runtime_properties(cx, deployment_id)
            for ni in nodes:
                rp = ni.get("runtime_properties") or {}
                if rp:
                    redacted = _redact_runtime_properties(rp)
                    click.echo(f"\nnode {ni.get('node_id')!r} runtime_properties:")
                    click.echo(json.dumps(redacted, indent=2, sort_keys=True)[:4000])

    @blueprint.command("onboard-bmc")
    @click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
    @click.option(
        "--host",
        required=True,
        help="BMC IPv4 or FQDN (e.g. 10.10.1.11).",
    )
    @click.option(
        "--deployment-id",
        default=None,
        help="Deployment id (defaults to a slug derived from --host).",
    )
    @click.option(
        "--username",
        "bmc_username",
        default="admin",
        show_default=True,
        help="BMC account username.",
    )
    @click.option(
        "--secret-key",
        "bmc_secret_key",
        default="dapo_bmc_password",
        show_default=True,
        help="DAP Secret name to hold the BMC password.",
    )
    @click.option(
        "--action",
        default="get_systems",
        show_default=True,
        help="Initial Redfish op (get_systems, power_on, set_boot_dev_pxe, ...).",
    )
    @click.option("--insecure/--secure", default=True)
    def onboard_bmc(
        cluster: str,
        host: str,
        deployment_id: str | None,
        bmc_username: str,
        bmc_secret_key: str,
        action: str,
        insecure: bool,
    ) -> None:
        """One-shot Supermicro Redfish onboarding.

        Pulls the BMC password from the age store (DAPO_BMC_PASSWORD),
        upserts it as an encrypted DAP Secret keyed by ``--secret-key``,
        tars + uploads the supermicro-redfish blueprint if missing,
        then creates a deployment named after the BMC host and runs
        ``install`` with the configured action against it.

        The BMC password is NEVER passed as a deployment input - only
        the secret key name. The orchestrator holds the value in its
        encrypted secret store and resolves it at execution time via
        the blueprint's ``{ get_secret: ... }`` reference. This means
        the postgres-backed deployment record contains the key name
        only, not the password itself.
        """
        bmc_pw = get_credential("DAPO_BMC_PASSWORD")
        if not bmc_pw:
            raise SddcError(
                "DAPO_BMC_PASSWORD not in age store; `sddc creds set-from-file DAPO_BMC_PASSWORD <path>` it."
            )

        portal_url, orch_url = _load_dap_endpoints(cluster)
        cid, csec, org = _require_api_creds()

        # Derive a deployment id from the host if not given.
        dep_id = deployment_id or "bmc-" + host.replace(".", "-")

        token = _mint_bearer(portal_url, cid, csec, org, insecure=insecure)
        with _orch_client(orch_url, token, insecure=insecure) as cx:
            # 1. push BMC password into the DAP Secret store
            # (encrypted server-side). `is_hidden_value: true` means
            # even the orchestrator REST API will only return the
            # key name, never the plaintext value.
            click.echo(f"upserting DAP secret {bmc_secret_key!r} (encrypted server-side)")
            _upsert_secret(cx, bmc_secret_key, bmc_pw)

            # 2. ensure blueprint is uploaded
            if not _blueprint_exists(cx, SUPERMICRO_BLUEPRINT_ID):
                src = _repo_root() / BLUEPRINT_REPO_REL
                tar_path = _tar_blueprint(src)
                try:
                    click.echo(f"uploading bundled supermicro-redfish blueprint from {src}")
                    _upload_blueprint(
                        cx,
                        SUPERMICRO_BLUEPRINT_ID,
                        tar_path,
                        SUPERMICRO_MAIN_FILE,
                    )
                    _wait_blueprint_uploaded(cx, SUPERMICRO_BLUEPRINT_ID)
                finally:
                    tar_path.unlink(missing_ok=True)
            else:
                click.echo("supermicro-redfish blueprint already uploaded")

            # 3. ensure deployment exists.
            # Note: no `bmc_password` input - the blueprint resolves
            # it via `{get_secret: {get_input: bmc_password_secret_key}}`.
            inputs = {
                "bmc_host": host,
                "bmc_username": bmc_username,
                "bmc_password_secret_key": bmc_secret_key,
                "bmc_port": 443,
                "redfish_validate_certs": False,
                "action": action,
            }
            if not _deployment_exists(cx, dep_id):
                click.echo(f"creating deployment {dep_id}")
                _create_deployment(cx, dep_id, SUPERMICRO_BLUEPRINT_ID, inputs)
                _wait_deployment_created(cx, dep_id)
            else:
                click.echo(f"deployment {dep_id} already exists")

            # 4. run install
            click.echo(f"running install workflow against {host} (action={action})")
            exe = _execute_workflow(cx, dep_id, "install")
            result = _wait_execution(cx, exe["id"])
            click.echo(f"install workflow {exe['id']} terminated: {result.get('status')}")

            # 5. dump runtime properties (with redaction of any
            # accidentally-captured secret keys)
            nodes = _fetch_runtime_properties(cx, dep_id)
            for ni in nodes:
                rp = ni.get("runtime_properties") or {}
                if rp:
                    redacted = _redact_runtime_properties(rp)
                    click.echo(f"\nnode {ni.get('node_id')!r} runtime_properties:")
                    click.echo(json.dumps(redacted, indent=2, sort_keys=True)[:4000])
