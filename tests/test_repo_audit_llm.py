"""Tests for the repo-audit LLM client (`sddc.commands.repo_audit.llm`).

The subject is the transport, not the model: which origin gets the bearer, which
CA verifies it, what happens on a redirect, and how the client degrades against
an oMLX backend that serves no /metrics.

Nothing here touches the network. Every request is answered by a stub urllib
handler spliced into the opener the module builds, and any test that reaches a
real socket is a bug in the test.
"""

from __future__ import annotations

import email
import http.client
import json
import os
import ssl
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from sddc.commands.repo_audit import llm, scan
from sddc.output import SddcError

OVERRIDE = "https://override.test:9999"
_ENV_KEYS = (
    "SDDC_AUDIT_VLLM_URL",
    "SDDC_AUDIT_VLLM_TOKEN",
    "SDDC_AUDIT_VLLM_CA",
    "OMLX_API_KEY",
)


@pytest.fixture(autouse=True)
def _fresh_base(monkeypatch):
    """``_base()`` is lru_cached for the process, and the env it reads is shared
    with whatever ran before. Each test starts from a clean, uncached slate."""
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    llm._base.cache_clear()
    yield
    llm._base.cache_clear()


class _Response:
    """Stand-in for an HTTPResponse: enough for urllib's error processor, the
    redirect handler, and the module's ``with _open(...) as r`` reads."""

    def __init__(self, code: int, body: bytes = b"", headers: dict | None = None):
        self.code = code
        self.status = code
        self.msg = "stub"
        self.reason = "stub"
        self.url = "https://stub.test/"
        self._body = body
        self._headers = email.message_from_string("", _class=http.client.HTTPMessage)
        for key, value in (headers or {}).items():
            self._headers[key] = value

    def info(self):
        return self._headers

    def geturl(self) -> str:
        return self.url

    def read(self, *_args) -> bytes:
        return self._body

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


class _StubHTTP(urllib.request.BaseHandler):
    """Serves http and https opens from a canned callable instead of a socket."""

    handler_order = 100  # ahead of the real HTTP handlers in the same opener

    def __init__(self, respond):
        self._respond = respond
        self.requests: list[urllib.request.Request] = []

    def http_open(self, req):
        self.requests.append(req)
        return self._respond(req)

    https_open = http_open


def _install(monkeypatch, respond) -> _StubHTTP:
    """Wrap the module's opener factory so the stub answers, while the handlers
    under test (no-redirect, TLS context) stay exactly as the module built them."""
    stub = _StubHTTP(respond)
    real_opener = llm._opener

    def build(ctx):
        opener = real_opener(ctx)
        opener.add_handler(stub)
        return opener

    monkeypatch.setattr(llm, "_opener", build)
    return stub


def _json_response(payload: dict) -> _Response:
    return _Response(200, json.dumps(payload).encode())


_MODELS = {
    "data": [
        {"id": "Jundot--Qwen3.6-VL-32B-oQ4e"},
        {"id": "Jundot--Laguna-S-2.1-oQ4e"},
        {"id": "Jundot--Qwen3.6-35B-A3B-oQ4e-mtp"},
    ]
}


@pytest.fixture
def pinned_ca(monkeypatch, tmp_path):
    """A state repo holding the oMLX CA, with the TLS context builder recorded.

    The context builder is stubbed so the test needs no real certificate on disk;
    what it asserts is the wiring (which cafile the client would trust)."""
    (tmp_path / "config").mkdir()
    ca = tmp_path / "config" / "omlx-ca.pem"
    ca.write_text("placeholder, the context builder is stubbed in this test\n", encoding="utf-8")
    monkeypatch.setenv("SDDC_STATE_DIR", str(tmp_path))
    real_create = ssl.create_default_context
    seen: list[str | None] = []

    def fake_create(*args, cafile=None, **kwargs):
        seen.append(cafile)
        return real_create()

    monkeypatch.setattr(llm.ssl, "create_default_context", fake_create)
    return {"ca": ca, "cafiles": seen}


# --- backend resolution -----------------------------------------------------


def test_base_defaults_to_the_pinned_omlx_origin(monkeypatch):
    """No env: the pinned oMLX front, never a ClusterIP or a localhost guess."""
    assert llm._base() == llm.OMLX_URL == "https://192.168.6.10:8443"


def test_base_env_override_wins(monkeypatch):
    monkeypatch.setenv("SDDC_AUDIT_VLLM_URL", OVERRIDE + "/")
    llm._base.cache_clear()
    assert llm._base() == OVERRIDE


def test_no_k3s_registry_dependency():
    """The GB10 vLLM is being retired; this client must not drag its registry in."""
    source = Path(llm.__file__).read_text(encoding="utf-8")
    assert "sddc.commands.k3s" not in source


# --- credential binding -----------------------------------------------------


def test_bearer_is_sent_to_the_pinned_origin(monkeypatch, pinned_ca):
    monkeypatch.setenv("OMLX_API_KEY", "sekret-key")
    stub = _install(monkeypatch, lambda req: _json_response(_MODELS))

    assert llm.backend_available() is True

    assert stub.requests[0].get_header("Authorization") == "Bearer sekret-key"
    assert stub.requests[0].full_url.startswith(llm.OMLX_URL)
    assert pinned_ca["cafiles"] == [str(pinned_ca["ca"])]


def test_override_url_never_receives_the_omlx_key(monkeypatch):
    """The oMLX key is scoped to its origin: pointing the audit elsewhere must
    not carry the token to the new host."""
    monkeypatch.setenv("OMLX_API_KEY", "sekret-key")
    monkeypatch.setenv("SDDC_AUDIT_VLLM_URL", OVERRIDE)
    llm._base.cache_clear()
    stub = _install(monkeypatch, lambda req: _json_response(_MODELS))

    assert llm.backend_available() is True

    assert stub.requests[0].get_header("Authorization") is None


def test_override_url_uses_its_own_token(monkeypatch):
    monkeypatch.setenv("OMLX_API_KEY", "sekret-key")
    monkeypatch.setenv("SDDC_AUDIT_VLLM_TOKEN", "override-token")
    monkeypatch.setenv("SDDC_AUDIT_VLLM_URL", OVERRIDE)
    llm._base.cache_clear()
    stub = _install(monkeypatch, lambda req: _json_response(_MODELS))

    assert llm.backend_available() is True

    assert stub.requests[0].get_header("Authorization") == "Bearer override-token"


def test_bearer_over_plain_http_raises_before_any_io(monkeypatch):
    monkeypatch.setenv("SDDC_AUDIT_VLLM_URL", "http://plain.test:8000")
    monkeypatch.setenv("SDDC_AUDIT_VLLM_TOKEN", "override-token")
    llm._base.cache_clear()

    def never(req):
        raise AssertionError(f"a credentialed plain-http request reached the wire: {req.full_url}")

    stub = _install(monkeypatch, never)

    with pytest.raises(SddcError, match="plain http"):
        llm.chat("classify this")

    assert stub.requests == []


def test_plain_http_without_a_token_still_works(monkeypatch):
    """The guard is about the credential, not about http: a tokenless override
    (a local port-forward) keeps working."""
    monkeypatch.setenv("SDDC_AUDIT_VLLM_URL", "http://plain.test:8000")
    llm._base.cache_clear()
    stub = _install(monkeypatch, lambda req: _json_response(_MODELS))

    assert llm.backend_available() is True

    assert stub.requests[0].get_header("Authorization") is None


# --- TLS trust --------------------------------------------------------------


def test_missing_ca_raises_rather_than_skipping_verification(monkeypatch, tmp_path):
    monkeypatch.setenv("SDDC_STATE_DIR", str(tmp_path))
    stub = _install(monkeypatch, lambda req: _json_response(_MODELS))

    with pytest.raises(SddcError, match="CA bundle not found"):
        llm.backend_available()

    assert stub.requests == []


def test_override_ca_env_is_honored(monkeypatch, tmp_path):
    ca = tmp_path / "override-ca.pem"
    ca.write_text("placeholder\n", encoding="utf-8")
    monkeypatch.setenv("SDDC_AUDIT_VLLM_URL", OVERRIDE)
    monkeypatch.setenv("SDDC_AUDIT_VLLM_CA", str(ca))
    llm._base.cache_clear()
    real_create = ssl.create_default_context
    seen: list[str | None] = []

    def fake_create(*args, cafile=None, **kwargs):
        seen.append(cafile)
        return real_create()

    monkeypatch.setattr(llm.ssl, "create_default_context", fake_create)
    _install(monkeypatch, lambda req: _json_response(_MODELS))

    assert llm.backend_available() is True

    assert seen == [str(ca)]


def test_override_ca_env_pointing_nowhere_raises(monkeypatch, tmp_path):
    monkeypatch.setenv("SDDC_AUDIT_VLLM_URL", OVERRIDE)
    monkeypatch.setenv("SDDC_AUDIT_VLLM_CA", str(tmp_path / "absent.pem"))
    llm._base.cache_clear()
    _install(monkeypatch, lambda req: _json_response(_MODELS))

    with pytest.raises(SddcError, match="missing file"):
        llm.backend_available()


# --- redirect refusal -------------------------------------------------------


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.test/v1/models",  # cross-origin: the bearer would follow
        "http://192.168.6.10:8080/v1/models",  # same host, downgraded to plain http
        "/v1/models-moved",  # same-origin: still refused, we do not guess intent
    ],
)
@pytest.mark.parametrize("code", [301, 302, 307, 308])
def test_credentialed_redirect_is_refused(monkeypatch, pinned_ca, location, code):
    monkeypatch.setenv("OMLX_API_KEY", "sekret-key")
    stub = _install(monkeypatch, lambda req: _Response(code, headers={"Location": location}))

    with pytest.raises(SddcError, match="refuses redirects"):
        llm.model_id()

    assert len(stub.requests) == 1  # the redirect was never followed


def test_redirect_refusal_survives_the_json_helpers(monkeypatch, pinned_ca):
    """backend_available swallows network errors on purpose (down laptop, regex
    tier). A refused redirect is a misconfiguration, so it must still surface."""
    monkeypatch.setenv("OMLX_API_KEY", "sekret-key")
    _install(monkeypatch, lambda req: _Response(302, headers={"Location": "https://evil.test/v1/models"}))

    with pytest.raises(SddcError, match="refuses redirects"):
        llm.backend_available()


# --- metrics degradation ----------------------------------------------------


def _metrics_body(running: float, waiting: float) -> bytes:
    return (
        f'vllm:num_requests_running{{model_name="q"}} {running}\n'
        f'vllm:num_requests_waiting{{model_name="q"}} {waiting}\n'
    ).encode()


def _no_sleep(monkeypatch) -> None:
    def boom(_seconds):
        raise AssertionError("wait_until_idle slept with no defer signal")

    monkeypatch.setattr(llm.time, "sleep", boom)


def test_metrics_404_means_no_defer_signal(monkeypatch, pinned_ca):
    """The oMLX front has no /metrics. That is 'proceed under the hard cap', not
    'idle, pile on', and never an unbounded wait."""
    monkeypatch.setenv("OMLX_API_KEY", "sekret-key")
    _no_sleep(monkeypatch)

    def respond(req):
        if req.full_url.endswith("/metrics"):
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
        return _json_response(_MODELS)

    _install(monkeypatch, respond)

    assert llm._metrics_snapshot() is None
    assert llm.has_slack() is True
    llm.wait_until_idle()


def test_unparseable_metrics_mean_no_defer_signal(monkeypatch, pinned_ca):
    monkeypatch.setenv("OMLX_API_KEY", "sekret-key")
    _no_sleep(monkeypatch)
    _install(monkeypatch, lambda req: _Response(200, b"<html>not prometheus</html>"))

    assert llm._metrics_snapshot() is None
    assert llm.has_slack() is True
    llm.wait_until_idle()


def test_missing_metrics_do_not_widen_the_hard_cap():
    """The absence of a signal must not read as spare capacity: the ceiling stays
    at the MacBook's proven envelope, matched by the scanner's worker pool."""
    assert llm.MAX_NUM_SEQS == 8
    if not os.environ.get("SDDC_AUDIT_AI_CONCURRENCY"):
        assert scan._AI_CONCURRENCY == 8


def test_vllm_metrics_still_drive_the_defer(monkeypatch):
    """An override URL that does serve metrics keeps the original behavior."""
    monkeypatch.setenv("SDDC_AUDIT_VLLM_URL", OVERRIDE)
    llm._base.cache_clear()
    body = {"value": _metrics_body(2, 0)}
    _install(monkeypatch, lambda req: _Response(200, body["value"]))

    assert llm._metrics_snapshot() == (2.0, 0.0)
    assert llm.has_slack() is True

    body["value"] = _metrics_body(3, 1)
    assert llm.has_slack() is False  # something is queued: back off

    body["value"] = _metrics_body(llm.MAX_NUM_SEQS, 0)
    assert llm.has_slack() is False  # at the seq cap


# --- model selection --------------------------------------------------------


def test_model_id_prefers_the_qwen36_chat_build(monkeypatch, pinned_ca):
    """The oMLX server lists several models (VL, Laguna-S). Pick the chat model
    by name, not by list order."""
    monkeypatch.setenv("OMLX_API_KEY", "sekret-key")
    _install(monkeypatch, lambda req: _json_response(_MODELS))

    assert llm.model_id() == "Jundot--Qwen3.6-35B-A3B-oQ4e-mtp"


def test_model_selection_is_order_independent():
    ids = [e["id"] for e in _MODELS["data"]]
    for rotation in range(len(ids)):
        rotated = ids[rotation:] + ids[:rotation]
        entries = [{"id": i} for i in rotated]
        assert llm._select_model(entries) == "Jundot--Qwen3.6-35B-A3B-oQ4e-mtp"


def test_model_selection_prefers_the_oq4e_build():
    entries = [
        {"id": "some-org/Qwen3.6-35B-A3B-bf16"},
        {"id": "Jundot--Qwen3.6-35B-A3B-oQ4e-mtp"},
    ]
    assert llm._select_model(entries) == "Jundot--Qwen3.6-35B-A3B-oQ4e-mtp"


def test_model_selection_avoids_the_vision_model():
    entries = [{"id": "Jundot--Qwen3.6-VL-32B-oQ4e"}, {"id": "Jundot--Laguna-S-2.1-oQ4e"}]
    assert llm._select_model(entries) == "Jundot--Laguna-S-2.1-oQ4e"


def test_model_id_falls_back_when_the_backend_is_down(monkeypatch, pinned_ca):
    monkeypatch.setenv("OMLX_API_KEY", "sekret-key")

    def down(req):
        raise urllib.error.URLError("connection refused")

    _install(monkeypatch, down)

    assert llm.model_id() == llm._FALLBACK_MODEL == "Jundot--Qwen3.6-35B-A3B-oQ4e-mtp"
    assert llm.backend_available() is False


# --- the whole call ---------------------------------------------------------


def test_chat_posts_with_the_bearer_and_returns_content(monkeypatch, pinned_ca):
    monkeypatch.setenv("OMLX_API_KEY", "sekret-key")
    _no_sleep(monkeypatch)

    def respond(req):
        if req.full_url.endswith("/metrics"):
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
        if req.full_url.endswith("/v1/models"):
            return _json_response(_MODELS)
        payload = json.loads(req.data)
        assert payload["model"] == "Jundot--Qwen3.6-35B-A3B-oQ4e-mtp"
        assert payload["chat_template_kwargs"] == {"enable_thinking": False}
        return _json_response({"choices": [{"message": {"content": "ok"}}]})

    stub = _install(monkeypatch, respond)

    assert llm.chat("classify this") == "ok"

    post = stub.requests[-1]
    assert post.get_method() == "POST"
    assert post.get_header("Authorization") == "Bearer sekret-key"
    assert post.get_header("Content-type") == "application/json"
