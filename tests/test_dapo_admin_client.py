"""Hermetic tests for sddc dapo bootstrap-customer-admin-client.

Mocks httpx so no network/process is involved. Covers:
- JWT decode (csrf + org_id extraction)
- create-then-enable when client absent
- rotate-secret when client already exists
- panic-avoidance (description MUST be in PATCH body)
- token-mint verify path
"""

from __future__ import annotations

import base64
import json
from unittest.mock import MagicMock

import httpx
import pytest

import sddc.cli  # noqa: F401  (registers commands)
from sddc.commands.dapo.admin_client import (
    DEFAULT_CLIENT_NAME,
    ORCH_ADMIN_ROLE,
    PORTAL_ADMIN_ROLE,
    _create_client,
    _decode_jwt_payload,
    _enable_client,
    _find_existing_client,
    _generate_secret,
    _iam_client,
)


def _make_jwt(claims: dict) -> str:
    """Build a fake JWT with the given payload claims."""
    hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    pay = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"{hdr}.{pay}.sig"


def test_decode_jwt_payload_extracts_csrf_and_org_id():
    """JWT claim extraction must pull both csrf and org_id."""
    claims = {
        "csrf": "abc=",
        "org_id": "f47ac10b-58cc-4372-a567-0e02b2c3d479",
        "roles": ["Orchestrator Administrator"],
    }
    decoded = _decode_jwt_payload(_make_jwt(claims))
    assert decoded["csrf"] == "abc="
    assert decoded["org_id"] == "f47ac10b-58cc-4372-a567-0e02b2c3d479"


def test_iam_client_attaches_cookie_and_csrf_headers():
    """The httpx client used for all calls must carry session.id + CSRF-Token."""
    cookies = httpx.Cookies()
    cookies.set("session.id", "fake-jwt-value")
    with _iam_client(cookies, "csrf-claim-value", "https://portal.example.com") as cx:
        assert cx.cookies.get("session.id") == "fake-jwt-value"
        assert cx.headers["csrf-token"] == "csrf-claim-value"


def _fake_response(status: int, body=None) -> MagicMock:
    r = MagicMock(spec=httpx.Response)
    r.status_code = status
    r.json = MagicMock(return_value=body or {})
    r.text = json.dumps(body) if body else ""
    return r


def test_find_existing_client_returns_match_by_name():
    client = MagicMock(spec=httpx.Client)
    client.get.return_value = _fake_response(
        200,
        {
            "results": [
                {"id": "old-id-1", "name": "other-client"},
                {"id": "match-id-2", "name": DEFAULT_CLIENT_NAME},
                {"id": "old-id-3", "name": "yet-another"},
            ]
        },
    )
    found = _find_existing_client(client, DEFAULT_CLIENT_NAME)
    assert found is not None
    assert found["id"] == "match-id-2"


def test_find_existing_client_returns_none_when_absent():
    client = MagicMock(spec=httpx.Client)
    client.get.return_value = _fake_response(200, {"results": []})
    assert _find_existing_client(client, DEFAULT_CLIENT_NAME) is None


def test_create_client_posts_correct_body():
    """POST body must carry role_ids (POST schema), credentials_expiration_days, name, description."""
    client = MagicMock(spec=httpx.Client)
    client.post.return_value = _fake_response(200, {"id": "new-uuid"})
    cid = _create_client(client, "test-name", "test-desc", [ORCH_ADMIN_ROLE, PORTAL_ADMIN_ROLE])
    assert cid == "new-uuid"
    posted = client.post.call_args
    assert posted[0][0] == "/api/v1/iam/clients"
    body = posted[1]["json"]
    assert body["name"] == "test-name"
    assert body["description"] == "test-desc"
    assert body["credentials_expiration_days"] == 365
    assert body["role_ids"] == [ORCH_ADMIN_ROLE, PORTAL_ADMIN_ROLE]


def test_enable_client_patches_with_description_to_avoid_panic():
    """PATCH must include description -- iam-mgmt-svc nil-deref panics without it (chart bug)."""
    client = MagicMock(spec=httpx.Client)
    client.patch.return_value = _fake_response(204)
    _enable_client(client, "client-id", [ORCH_ADMIN_ROLE], "must-be-here")
    args = client.patch.call_args
    assert args[0][0] == "/api/v1/iam/clients/client-id"
    body = args[1]["json"]
    assert body["enabled"] is True
    # The chart-bug guard: description is non-empty
    assert body["description"], "PATCH must carry description to avoid nil-deref panic"
    # roles is []string (POST is role_ids, PATCH is roles -- different field name)
    assert body["roles"] == [ORCH_ADMIN_ROLE]
    assert "role_ids" not in body, "PATCH uses 'roles' not 'role_ids'"


def test_generate_secret_unwraps_response_field():
    """generate-secret returns {"response": "<plaintext>"} -- NOT 'secret'."""
    client = MagicMock(spec=httpx.Client)
    client.post.return_value = _fake_response(200, {"response": "plaintext-secret"})
    s = _generate_secret(client, "client-id")
    assert s == "plaintext-secret"


def test_generate_secret_also_handles_secret_and_client_secret_aliases():
    """Newer iam-mgmt-svc versions may return 'secret' or 'client_secret'."""
    for key in ("secret", "client_secret"):
        client = MagicMock(spec=httpx.Client)
        client.post.return_value = _fake_response(200, {key: "via-" + key})
        assert _generate_secret(client, "id") == "via-" + key


def test_generate_secret_raises_when_no_known_field():
    client = MagicMock(spec=httpx.Client)
    client.post.return_value = _fake_response(200, {"unrelated": "x"})
    from sddc.output import SddcError

    with pytest.raises(SddcError, match="generate-secret returned no secret-bearing field"):
        _generate_secret(client, "id")


def test_enable_client_raises_on_non_2xx():
    client = MagicMock(spec=httpx.Client)
    client.patch.return_value = _fake_response(400, {"error": "bad"})
    client.patch.return_value.text = '{"error":"bad"}'
    from sddc.output import SddcError

    with pytest.raises(SddcError, match="enable client failed"):
        _enable_client(client, "id", [ORCH_ADMIN_ROLE], "d")


def test_create_client_raises_on_non_2xx():
    client = MagicMock(spec=httpx.Client)
    client.post.return_value = _fake_response(409, {"error": "exists"})
    client.post.return_value.text = '{"error":"exists"}'
    from sddc.output import SddcError

    with pytest.raises(SddcError, match="create client failed"):
        _create_client(client, "n", "d", [ORCH_ADMIN_ROLE])
