"""Hermetic tests for sddc dapo blueprint.

Mocks httpx so no network is involved. Covers the load-bearing
DAP-orchestrator API-contract details that took an evening of probing
to discover, so a future regression would surface immediately:

- Bearer mint URL-encodes the secret (it contains + / =).
- Upload uses ``multipart/form-data`` with a ``params`` (JSON) form
  field + a ``blueprint_archive`` file part, NOT a raw octet-stream
  body + query params.
- Orchestrator API calls are authenticated via ``Cookie: session.id``,
  NOT ``Authorization: Bearer``.
- ``_repo_root`` walks up to find the bundled blueprint.
"""

from __future__ import annotations

import json
import tarfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

import sddc.cli  # noqa: F401  (registers commands)
from sddc.commands.dapo.blueprint import (
    BLUEPRINT_REPO_REL,
    SUPERMICRO_MAIN_FILE,
    _blueprint_exists,
    _create_deployment,
    _deployment_exists,
    _execute_workflow,
    _mint_bearer,
    _orch_client,
    _redact_runtime_properties,
    _repo_root,
    _tar_blueprint,
    _upload_blueprint,
    _upsert_secret,
    _wait_blueprint_uploaded,
    _wait_execution,
)


def _resp(status: int, *, body: dict | None = None, text: str = "") -> MagicMock:
    """Build a httpx-shaped mock response."""
    r = MagicMock(spec=httpx.Response)
    r.status_code = status
    r.text = text or (json.dumps(body) if body else "")
    r.json.return_value = body or {}
    return r


def test_mint_bearer_urlencodes_form_body():
    """The plaintext client_secret routinely contains + / = - those
    bytes MUST be URL-encoded in the application/x-www-form-urlencoded
    body or the OIDC server returns ``failed to validate client
    credentials``. httpx ``data=`` handles this when the body is a
    dict, but a regression to ``content=`` (raw bytes) would silently
    break this. Assert the dict form is used.
    """
    captured = {}

    def fake_post(self, url, data=None, **kw):
        captured["url"] = url
        captured["data"] = data
        return _resp(200, body={"access_token": "TOK.PAYLOAD.SIG"})

    # Use a value that exercises the +/= URL-encoding requirement
    # without looking like a real base64-encoded secret on a casual
    # scan.
    fake_secret = "TEST_FAKE_SECRET_+_/_=_NEVER_USE"
    with patch.object(httpx.Client, "post", new=fake_post):
        token = _mint_bearer(
            "https://portal.example",
            "cid",
            fake_secret,
            "org",
        )

    assert token == "TOK.PAYLOAD.SIG"
    assert captured["url"].endswith("/api/v1/oidc/token")
    assert captured["data"]["grant_type"] == "client_credentials"
    assert captured["data"]["client_secret"] == fake_secret
    assert captured["data"]["org_id"] == "org"


def test_mint_bearer_raises_on_no_access_token():
    def fake_post(self, url, data=None, **kw):
        return _resp(200, body={})

    with patch.object(httpx.Client, "post", new=fake_post):
        with pytest.raises(Exception, match="no access_token"):
            _mint_bearer("https://p", "c", "s", "o")


def test_orch_client_uses_session_id_cookie_not_authorization():
    """Cookie path is the only working channel - Authorization: Bearer
    trips orchestrator session-svc's base64-decode of the raw header
    value at the space in ``Bearer ``.
    """
    cx = _orch_client("https://orch.example", "JWT.GOES.HERE")
    try:
        assert cx.cookies.get("session.id") == "JWT.GOES.HERE"
        # No Authorization header set; only Accept.
        assert "Authorization" not in cx.headers
        assert cx.headers.get("Accept") == "application/json"
    finally:
        cx.close()


def test_upload_blueprint_uses_multipart_with_params_and_archive_field(tmp_path):
    """The DAP wrapping requires multipart/form-data with EXACTLY two
    parts: a ``params`` field carrying JSON + a ``blueprint_archive``
    file part. A naive PUT with the tar as raw body + query params
    422s with ``Validation error on field: params``. Lock that in.
    """
    tar_path = tmp_path / "bp.tar.gz"
    tar_path.write_bytes(b"FAKE-TAR-BYTES")

    captured = {}

    def fake_put(self, url, files=None, **kw):
        captured["url"] = url
        captured["files"] = files
        captured["other_kwargs"] = {k: v for k, v in kw.items() if v is not None}
        return _resp(201, body={"id": "bp", "state": "pending"})

    with patch.object(httpx.Client, "put", new=fake_put):
        cx = httpx.Client(base_url="https://orch.example")
        _upload_blueprint(cx, "bp", tar_path, "svc.yaml")

    # Two parts: params + blueprint_archive.
    field_names = [f[0] for f in captured["files"]]
    assert field_names == ["params", "blueprint_archive"], (
        "upload MUST send `params` and `blueprint_archive` in that order; "
        "other field names (archive/file/resource) all 400 with "
        "archive-missing"
    )
    # params is a JSON-encoded application/json form field.
    params_tuple = captured["files"][0][1]
    assert params_tuple[0] is None, "params field must have no filename"
    assert params_tuple[2] == "application/json"
    parsed = json.loads(params_tuple[1])
    assert parsed["application_file_name"] == "svc.yaml"
    assert parsed["visibility"] == "tenant"
    # blueprint_archive carries the tar bytes.
    archive_tuple = captured["files"][1][1]
    assert archive_tuple[1] == b"FAKE-TAR-BYTES"
    assert archive_tuple[2] == "application/octet-stream"
    # No content= or query params should be set on the upload (those
    # were the broken paths).
    assert "content" not in captured["other_kwargs"]
    assert "params" not in captured["other_kwargs"]


def test_upload_blueprint_raises_on_non_2xx_status(tmp_path):
    tar_path = tmp_path / "bp.tar.gz"
    tar_path.write_bytes(b"x")

    def fake_put(self, url, **kw):
        return _resp(422, text='{"messages":[{"message":"validation"}]}')

    with patch.object(httpx.Client, "put", new=fake_put):
        cx = httpx.Client(base_url="https://orch.example")
        with pytest.raises(Exception, match="blueprint upload failed"):
            _upload_blueprint(cx, "bp", tar_path, "svc.yaml")


def test_blueprint_exists_returns_true_on_200_false_on_404():
    cx = httpx.Client(base_url="https://orch.example")

    def fake_get(self, url, **kw):
        return _resp(200 if "found" in url else 404, body={})

    with patch.object(httpx.Client, "get", new=fake_get):
        assert _blueprint_exists(cx, "found") is True
        assert _blueprint_exists(cx, "missing") is False


def test_wait_blueprint_uploaded_short_circuits_on_uploaded_state():
    """state=uploaded -> return immediately, don't loop forever."""
    cx = httpx.Client(base_url="https://orch.example")

    def fake_get(self, url, **kw):
        return _resp(200, body={"state": "uploaded", "main_file_name": "svc.yaml"})

    with patch.object(httpx.Client, "get", new=fake_get):
        body = _wait_blueprint_uploaded(cx, "bp", timeout=30)
        assert body["state"] == "uploaded"


def test_wait_blueprint_uploaded_raises_on_failed_uploading_state():
    cx = httpx.Client(base_url="https://orch.example")

    def fake_get(self, url, **kw):
        return _resp(200, body={"state": "failed_uploading", "error": "boom"})

    with patch.object(httpx.Client, "get", new=fake_get):
        with pytest.raises(Exception, match="boom"):
            _wait_blueprint_uploaded(cx, "bp", timeout=30)


def test_execute_workflow_posts_force_false_by_default():
    cx = httpx.Client(base_url="https://orch.example")
    captured = {}

    def fake_post(self, url, json=None, **kw):
        captured["url"] = url
        captured["body"] = json
        return _resp(201, body={"id": "exec-1", "status": "pending"})

    with patch.object(httpx.Client, "post", new=fake_post):
        exe = _execute_workflow(cx, "dep", "install")
        assert exe["id"] == "exec-1"
        assert captured["body"] == {
            "deployment_id": "dep",
            "workflow_id": "install",
            "force": False,
        }


def test_wait_execution_returns_on_terminated():
    cx = httpx.Client(base_url="https://orch.example")

    def fake_get(self, url, **kw):
        return _resp(200, body={"status": "terminated", "id": "exec-1"})

    with patch.object(httpx.Client, "get", new=fake_get):
        body = _wait_execution(cx, "exec-1", timeout=30)
        assert body["status"] == "terminated"


def test_wait_execution_raises_on_failed():
    cx = httpx.Client(base_url="https://orch.example")

    def fake_get(self, url, **kw):
        return _resp(200, body={"status": "failed", "error_message": "nope"})

    with patch.object(httpx.Client, "get", new=fake_get):
        with pytest.raises(Exception, match="nope"):
            _wait_execution(cx, "exec-1", timeout=30)


def test_create_deployment_posts_blueprint_id_and_inputs():
    cx = httpx.Client(base_url="https://orch.example")
    captured = {}

    def fake_put(self, url, json=None, **kw):
        captured["url"] = url
        captured["body"] = json
        return _resp(201, body={"id": "dep"})

    with patch.object(httpx.Client, "put", new=fake_put):
        _create_deployment(cx, "dep", "bp", {"foo": "bar"})

    assert captured["url"] == "/api/v3.1/deployments/dep"
    assert captured["body"]["blueprint_id"] == "bp"
    assert captured["body"]["inputs"] == {"foo": "bar"}
    assert captured["body"]["visibility"] == "tenant"


def test_deployment_exists_returns_true_on_200_false_on_404():
    cx = httpx.Client(base_url="https://orch.example")

    def fake_get(self, url, **kw):
        return _resp(200 if "found" in url else 404, body={})

    with patch.object(httpx.Client, "get", new=fake_get):
        assert _deployment_exists(cx, "found") is True
        assert _deployment_exists(cx, "missing") is False


def test_tar_blueprint_produces_archive_with_dir_name_arcname(tmp_path):
    """Cloudify expects the tar to extract into a single top-level dir
    named after the blueprint id; a flat tar fails parsing.
    """
    src = tmp_path / "supermicro-redfish-test"
    src.mkdir()
    (src / "svc.yaml").write_text("foo: bar\n")
    tar = _tar_blueprint(src)
    try:
        with tarfile.open(tar) as tf:
            names = tf.getnames()
        # Every entry must start with the dir name.
        assert all(n.startswith("supermicro-redfish-test") for n in names), (
            f"tar contents not rooted at dir name: {names}"
        )
    finally:
        Path(tar).unlink(missing_ok=True)


def test_repo_root_finds_blueprints_catalog():
    """``_repo_root`` walks up from the module path until it finds
    ``blueprints/catalog``. In the live monorepo that is the sddcinfo
    root.
    """
    root = _repo_root()
    assert (root / "blueprints" / "catalog").is_dir()


def test_bundled_blueprint_path_resolves():
    """The bundled supermicro-redfish blueprint must exist at the
    documented path so ``onboard-bmc`` doesn't break on a path typo.
    """
    src = _repo_root() / BLUEPRINT_REPO_REL
    assert src.is_dir(), f"bundled blueprint dir missing: {src}"
    assert (src / SUPERMICRO_MAIN_FILE).is_file(), f"bundled main file missing: {src / SUPERMICRO_MAIN_FILE}"


def test_supermicro_blueprint_imports_and_dell_nodes_root_present():
    """Regression guard: the bundled blueprint MUST declare
    ``dell.nodes.Root: {}`` and import ``plugin:ansible-plugin``. The
    plugin's Executor type derives from dell.nodes.Root but the plugin
    yaml does NOT define it - without the inline declaration, upload
    fails with ``Missing definition for type 'dell.nodes.Root'``.
    """
    src = _repo_root() / BLUEPRINT_REPO_REL / SUPERMICRO_MAIN_FILE
    text = src.read_text()
    assert "plugin:ansible-plugin" in text, "blueprint must import ansible-plugin"
    assert "dell.nodes.Root: {}" in text, (
        "blueprint must declare dell.nodes.Root inline (the ansible "
        "plugin's Executor derives from it but the plugin yaml does "
        "NOT define it)"
    )
    # DSL 1.5 is required because nativeedge-plugin uses item_type:.
    assert "tosca_definitions_version: cloudify_dsl_1_5" in text


def test_upsert_secret_sets_hidden_value_and_update_if_exists():
    """Regression guard: the DAP secret upsert MUST set both
    ``is_hidden_value: true`` (so the REST API never returns the
    plaintext value back to clients) and ``update_if_exists: true``
    (so repeated runs rotate instead of 409-ing).
    """
    captured = {}

    def fake_put(self, url, json=None, **kw):
        captured["url"] = url
        captured["body"] = json
        return _resp(200, body={"key": "dapo_bmc_password", "is_hidden_value": True})

    with patch.object(httpx.Client, "put", new=fake_put):
        cx = httpx.Client(base_url="https://orch.example")
        _upsert_secret(cx, "dapo_bmc_password", "test-pw")

    assert captured["url"] == "/api/v3.1/secrets/dapo_bmc_password"
    assert captured["body"]["update_if_exists"] is True, "MUST set update_if_exists=true so secret rotation works"
    assert captured["body"]["is_hidden_value"] is True, (
        "MUST set is_hidden_value=true so the secret value is never returned by GET /api/v3.1/secrets/<key>"
    )
    assert captured["body"]["visibility"] == "tenant"


def test_upsert_secret_raises_on_non_2xx():
    cx = httpx.Client(base_url="https://orch.example")

    def fake_put(self, url, **kw):
        return _resp(500, text='{"messages":[{"message":"backend"}]}')

    with patch.object(httpx.Client, "put", new=fake_put):
        with pytest.raises(Exception, match="upsert secret"):
            _upsert_secret(cx, "k", "v")


def test_redact_runtime_properties_masks_password_keys():
    """Defence-in-depth: any runtime_property whose key looks like a
    secret is masked at the CLI before stdout, regardless of whether
    DAP's `sensitive_keys` masking caught it upstream.
    """
    rp = {
        "bmc_password": "should-not-appear",
        "client_secret": "should-not-appear",
        "api_token": "should-not-appear",
        "private_key": "should-not-appear",
        "manufacturer": "Supermicro",
        "model": "SYS-E200-8D",
        "nested": {
            "bmc_password": "should-not-appear-deep",
            "power_state": "On",
        },
        "list_with_pw": [
            {"password": "deep-in-list", "host": "10.10.1.11"},
        ],
    }
    out = _redact_runtime_properties(rp)
    assert out["bmc_password"] == "<redacted>"
    assert out["client_secret"] == "<redacted>"
    assert out["api_token"] == "<redacted>"
    assert out["private_key"] == "<redacted>"
    assert out["manufacturer"] == "Supermicro"
    assert out["model"] == "SYS-E200-8D"
    assert out["nested"]["bmc_password"] == "<redacted>"
    assert out["nested"]["power_state"] == "On"
    assert out["list_with_pw"][0]["password"] == "<redacted>"
    assert out["list_with_pw"][0]["host"] == "10.10.1.11"


def test_supermicro_blueprint_uses_get_secret_for_bmc_password():
    """Regression guard: the blueprint MUST resolve ``bmc_password``
    via ``{ get_secret: ... }``, NOT via ``{ get_input: bmc_password }``.
    The former pulls from the orchestrator's encrypted secret store at
    execution time; the latter stores the plaintext value in the
    postgres-backed deployment record.
    """
    src = _repo_root() / BLUEPRINT_REPO_REL / SUPERMICRO_MAIN_FILE
    text = src.read_text()
    assert "bmc_password: { get_secret:" in text, (
        "bmc_password MUST be resolved via { get_secret: ... } - "
        "passing it as a deployment input would persist plaintext in "
        "postgres"
    )
    assert "{ get_input: bmc_password }" not in text, (
        "blueprint MUST NOT reference bmc_password as a direct input (would land plaintext in the deployment record)"
    )
    assert "bmc_password_secret_key:" in text, (
        "blueprint must declare a `bmc_password_secret_key` input - "
        "the secret KEY name (not value) is what gets stored in "
        "the deployment record"
    )


def test_supermicro_blueprint_is_ascii_only():
    """The DAP blueprint parser rejects non-ASCII bytes with
    ``illegal characters in line: N, column: M``. Locked in 2026-05-20
    after an em-dash in a comment broke upload.
    """
    src = _repo_root() / BLUEPRINT_REPO_REL / SUPERMICRO_MAIN_FILE
    data = src.read_bytes()
    bad = [(i, byte) for i, byte in enumerate(data) if byte > 0x7F]
    assert not bad, (
        f"blueprint contains non-ASCII bytes at offsets: "
        f"{bad[:5]} (and {max(0, len(bad) - 5)} more) - DAP parser "
        f"will reject the upload"
    )


def test_supermicro_blueprint_wires_cloudify_lifecycle_to_dell_tasks():
    """Regression guard: without these bindings, the standard ``install``
    workflow logs ``Node instance started (nothing to do)`` and never
    runs the playbook. Dell binds the Executor's ops to
    ``dell.interfaces.lifecycle``; the blueprint must mirror that on
    ``cloudify.interfaces.lifecycle`` for ``install`` / ``uninstall``
    to drive the playbook.
    """
    src = _repo_root() / BLUEPRINT_REPO_REL / SUPERMICRO_MAIN_FILE
    text = src.read_text()
    # Both interface names must appear; precreate/start/poststart/delete
    # bindings must be wired.
    assert "cloudify.interfaces.lifecycle" in text
    assert "ansible.plugins_ansible.tasks.precreate" in text
    assert "ansible.plugins_ansible.tasks.run" in text
    assert "ansible.plugins_ansible.tasks.store_facts" in text
    assert "ansible.plugins_ansible.tasks.cleanup" in text
    # The inputs must use {get_property: [SELF, ...]} (resolved values,
    # NOT schema defaults). A regression to ``default:`` wrappers
    # serialises descriptors instead of values and breaks ``run``.
    assert "{ get_property: [SELF, sources] }" in text
    assert "{ get_property: [SELF, run_data] }" in text
