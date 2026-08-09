"""Tests for the AI gateway context-guard hook + the multi-file ConfigMap helper.

``context_guard.py`` runs inside the litellm container and imports
``litellm.integrations.custom_logger``, which is not a sddc-cli dependency. We
stub that module, then load the hook by path (it lives under data/, not a
package) so the clamp math can be exercised hermetically.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import sys
import types

import yaml

from sddc.commands.aigw import _core

CTX = 262144


def _load_guard():
    """Load context_guard.py with a stubbed litellm CustomLogger base."""
    if "litellm.integrations.custom_logger" not in sys.modules:
        litellm = types.ModuleType("litellm")
        integrations = types.ModuleType("litellm.integrations")
        custom_logger = types.ModuleType("litellm.integrations.custom_logger")

        class CustomLogger:
            def __init__(self, *args, **kwargs) -> None:
                pass

        custom_logger.CustomLogger = CustomLogger
        litellm.integrations = integrations
        integrations.custom_logger = custom_logger
        sys.modules["litellm"] = litellm
        sys.modules["litellm.integrations"] = integrations
        sys.modules["litellm.integrations.custom_logger"] = custom_logger

    path = _core.data_dir() / "context_guard.py"
    spec = importlib.util.spec_from_file_location("context_guard", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _guard_with_count(mod, n_in: int):
    """A ContextGuard whose probe + counter are stubbed (no network)."""
    g = mod.ContextGuard()
    g._ctx = CTX
    g._model_id = "test-model"

    async def _probe():
        return CTX, "test-model"

    async def _count(_data, _model):
        return n_in, True  # exact, as if /tokenize answered

    g._probe_model = _probe  # type: ignore[method-assign]
    g._count_input = _count  # type: ignore[method-assign]
    return g


def _run(coro):
    return asyncio.run(coro)


def test_clamps_overflowing_request() -> None:
    """230k input + 32k requested output is reduced so input + output <= ctx."""
    mod = _load_guard()
    g = _guard_with_count(mod, 230145)
    data = {"messages": [{"role": "user", "content": "x"}], "max_tokens": 32000}
    out = _run(g.async_pre_call_hook({}, {}, data, "completion"))
    expected = CTX - 230145 - mod._EXACT_MARGIN  # exact count -> tiny margin
    assert out["max_tokens"] == expected
    assert 230145 + out["max_tokens"] <= CTX


def test_nearly_full_context_fits_in_remaining_room() -> None:
    """Input within ~1k of the window clamps to the real room, not an overflowing floor.

    Regression: a 1024 floor produced 261121 + 1024 = 262145 (over by 1) -> 400.
    """
    mod = _load_guard()
    n_in = 261121
    g = _guard_with_count(mod, n_in)
    data = {"messages": [{"role": "user", "content": "x"}], "max_tokens": 1024}
    out = _run(g.async_pre_call_hook({}, {}, data, "completion"))
    assert out["max_tokens"] == CTX - n_in - mod._EXACT_MARGIN  # 991
    assert n_in + out["max_tokens"] <= CTX


def test_input_exceeds_window_clamps_to_one() -> None:
    """When the input alone fills the window, max_tokens floors at 1 (never negative)."""
    mod = _load_guard()
    g = _guard_with_count(mod, CTX + 50)
    data = {"messages": [{"role": "user", "content": "x"}], "max_tokens": 4096}
    out = _run(g.async_pre_call_hook({}, {}, data, "completion"))
    assert out["max_tokens"] == 1


def test_half_context_ceiling() -> None:
    """A huge requested max_tokens is capped at ctx // 2 even with tiny input."""
    mod = _load_guard()
    g = _guard_with_count(mod, 1000)
    data = {"messages": [{"role": "user", "content": "x"}], "max_tokens": 200000}
    out = _run(g.async_pre_call_hook({}, {}, data, "completion"))
    assert out["max_tokens"] == CTX // 2


def test_small_explicit_max_tokens_passes_through() -> None:
    mod = _load_guard()
    g = _guard_with_count(mod, 1000)
    data = {"messages": [{"role": "user", "content": "x"}], "max_tokens": 4096}
    out = _run(g.async_pre_call_hook({}, {}, data, "completion"))
    assert out["max_tokens"] == 4096


def test_absent_max_tokens_left_untouched() -> None:
    """No max_tokens means vLLM self-limits; the hook must not add a cap."""
    mod = _load_guard()
    g = _guard_with_count(mod, 260000)
    data = {"messages": [{"role": "user", "content": "x"}]}
    out = _run(g.async_pre_call_hook({}, {}, data, "completion"))
    assert "max_tokens" not in out


def test_non_message_calls_ignored() -> None:
    mod = _load_guard()
    g = _guard_with_count(mod, 1000)
    data = {"input": "embed me", "max_tokens": 5}
    out = _run(g.async_pre_call_hook({}, {}, data, "embeddings"))
    assert out == data


def test_vllm_root_strips_trailing_v1(monkeypatch) -> None:
    """AIGW_VLLM_URL works whether set to the root or the openai base."""
    mod = _load_guard()
    monkeypatch.setenv("AIGW_VLLM_URL", "http://vllm:8010/v1")
    assert mod._vllm_root() == "http://vllm:8010"
    monkeypatch.setenv("AIGW_VLLM_URL", "http://vllm:8010")
    assert mod._vllm_root() == "http://vllm:8010"
    monkeypatch.setenv("AIGW_VLLM_URL", "http://vllm:8010/v1/")
    assert mod._vllm_root() == "http://vllm:8010"


def test_count_input_fallback_when_tokenize_down(monkeypatch) -> None:
    """When /tokenize is unreachable, fall back to a conservative chars/1.5 count."""
    mod = _load_guard()

    class _BoomClient:
        def __init__(self, *a, **k) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a) -> None:
            return None

        async def post(self, *a, **k):
            raise RuntimeError("tokenize down")

    monkeypatch.setattr(mod.httpx, "AsyncClient", _BoomClient)
    g = mod.ContextGuard()
    data = {"messages": [{"role": "user", "content": "hello"}], "system": "sys", "tools": []}
    n, exact = _run(g._count_input(data, "m"))
    assert exact is False
    payload = (
        # mirrors the fallback construction in the hook
        __import__("json").dumps(data["messages"])
        + __import__("json").dumps(data["system"])
        + __import__("json").dumps(data["tools"])
    )
    assert n == int(len(payload) / 1.5)


def _charcount_guard(mod):
    """Guard whose count == total content chars (1 char == 1 token), for trim tests."""
    g = mod.ContextGuard()
    g._ctx = CTX
    g._model_id = "m"

    async def _probe():
        return CTX, "m"

    async def _count(d, _m):
        msgs = mod._messages_for_tokenize(d)
        return sum(len(x["content"]) for x in msgs), True

    g._probe_model = _probe  # type: ignore[method-assign]
    g._count_input = _count  # type: ignore[method-assign]
    return g


def test_trim_drops_oldest_until_fits() -> None:
    mod = _load_guard()
    g = _charcount_guard(mod)
    data = {
        "messages": [{"role": "system", "content": "s" * 600}]
        + [{"role": "user", "content": "u" * 40000} for _ in range(8)],
    }
    new, dropped = _run(g._trim_messages_to_fit(data, CTX, mod._EXACT_MARGIN, "m"))
    cnt, _ = _run(g._count_input({"messages": new}, "m"))
    assert dropped > 0
    assert cnt <= CTX - mod._EXACT_MARGIN - mod._RESERVE_OUTPUT
    assert any(m["role"] == "system" for m in new)  # system always kept
    # the most recent message survives
    assert new[-1]["content"] == "u" * 40000


def test_hook_trims_when_input_fills_context() -> None:
    """A full context is trimmed so the request fits with room for output (unblocks /compact)."""
    mod = _load_guard()
    g = _charcount_guard(mod)
    data = {
        "messages": [{"role": "system", "content": "s" * 500}]
        + [{"role": "user", "content": "u" * 40000} for _ in range(8)],
        "max_tokens": 1024,
    }
    out = _run(g.async_pre_call_hook({}, {}, data, "completion"))
    cnt, _ = _run(g._count_input(out, "m"))
    assert cnt + out["max_tokens"] <= CTX
    assert out["max_tokens"] >= 1
    assert len(out["messages"]) < 9  # some oldest messages dropped
    assert any(m["role"] == "system" for m in out["messages"])


def test_hook_trim_disabled_by_env(monkeypatch) -> None:
    mod = _load_guard()
    monkeypatch.setenv("AIGW_TRIM_INPUT", "0")
    g = _charcount_guard(mod)
    msgs = [{"role": "user", "content": "u" * 300000}]  # alone exceeds the window
    data = {"messages": list(msgs), "max_tokens": 1024}
    out = _run(g.async_pre_call_hook({}, {}, data, "completion"))
    assert out["messages"] == msgs  # not trimmed
    assert out["max_tokens"] == 1  # clamped to the floor instead


def test_to_openai_tools_normalizes_anthropic() -> None:
    mod = _load_guard()
    anthropic = [{"name": "ls", "description": "list", "input_schema": {"type": "object"}}]
    out = mod._to_openai_tools(anthropic)
    assert out == [
        {
            "type": "function",
            "function": {"name": "ls", "description": "list", "parameters": {"type": "object"}},
        }
    ]
    openai = [{"type": "function", "function": {"name": "x"}}]
    assert mod._to_openai_tools(openai) == openai


def test_messages_for_tokenize_merges_system_to_front() -> None:
    """System content (mid-list or a separate field) is merged into one leading system.

    vLLM /tokenize rejects a system message that is not first, which otherwise
    forced the hook onto its overcounting char fallback.
    """
    mod = _load_guard()
    data = {
        "system": "top",
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "system", "content": "mid"},
            {"role": "assistant", "content": [{"type": "text", "text": "yo"}]},
        ],
    }
    out = mod._messages_for_tokenize(data)
    assert out[0]["role"] == "system"
    assert out[0]["content"] == "top\n\nmid"
    assert [m["role"] for m in out[1:]] == ["user", "assistant"]
    # No system message survives anywhere but index 0.
    assert all(m["role"] != "system" for m in out[1:])
    # Content blocks are flattened to text.
    assert out[2]["content"] == "yo"


def test_apply_configmap_from_files_keys_and_values(monkeypatch) -> None:
    """The multi-file CM helper renders distinct files with byte-exact content."""
    captured: dict[str, str] = {}

    def _fake_kubectl(*args, stdin=None, timeout=120):
        captured["stdin"] = stdin or ""
        return 0, ""

    monkeypatch.setattr(_core, "kubectl", _fake_kubectl)
    files = {"config.yaml": "model_list: []\n", "context_guard.py": "x = 1\n# multi\nline\n"}
    _core.apply_configmap_from_files("litellm-config", files)
    cm = yaml.safe_load(captured["stdin"])
    assert cm["kind"] == "ConfigMap"
    assert cm["metadata"]["name"] == "litellm-config"
    assert set(cm["binaryData"]) == set(files)
    for name, content in files.items():
        assert base64.b64decode(cm["binaryData"][name]).decode() == content
