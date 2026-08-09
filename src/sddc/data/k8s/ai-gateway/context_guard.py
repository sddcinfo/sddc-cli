"""LiteLLM pre-call hook: fit max_tokens to the model context window.

Runs INSIDE the litellm container (python 3.13, httpx present), mounted from the
gateway ConfigMap and registered via ``litellm_settings.callbacks``. Keep this
file compatible with the container python, NOT the repo's 3.14: use single
``except Exception:`` only (no PEP 758 multi-except syntax).

The AI gateway fronts one local vLLM coder with a fixed context window. A client
that sends ``input + max_tokens > window`` gets a hard 400 from vLLM. This hook
reduces an explicit ``max_tokens`` to the room left in the window so the request
succeeds with a smaller completion budget instead of failing.

It counts input tokens with vLLM's own ``/tokenize`` (passing tools, whose
schemas serialize into the prompt and which a local tokenizer undercounts by
~40%), mirroring the proven clamp in autosre's anthropic_proxy. Requests that
omit ``max_tokens`` are left untouched: vLLM self-limits them to the remaining
context, so they never trigger the 400 and must not be capped behind the client's
back.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

import httpx
from litellm.integrations.custom_logger import CustomLogger

log = logging.getLogger("context_guard")
# The container sets LITELLM_LOG, which configures litellm's own logger, but not
# this one: with no handler it would fall back to Python's lastResort, which
# drops INFO and hides the clamp decisions. Attach a stdout handler at INFO (and
# stop propagation to avoid double-logging) so the fit decisions show up in
# `kubectl logs`.
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)
    log.propagate = False

_DEFAULT_VLLM_ROOT = "http://autosre-vllm-local.autosre.svc:8010"
_FALLBACK_CTX = 262144  # used only if /v1/models cannot be probed
_EXACT_MARGIN = 32  # safety tokens to reserve when the count came from /tokenize
_MIN_USEFUL_OUTPUT = 512  # below this much room, the input is trimmed (if enabled)
_RESERVE_OUTPUT = 4096  # output room to free up when trimming a full context


def _trim_enabled() -> bool:
    """Whether to trim oldest messages when the input alone fills the window.

    On by default: a full context otherwise hard-400s, which also breaks /compact
    (it resends the whole conversation). Set AIGW_TRIM_INPUT=0 to disable.
    """
    return os.environ.get("AIGW_TRIM_INPUT", "1").strip().lower() not in ("0", "false", "no")


def _vllm_root() -> str:
    """Service root for vLLM, tolerating a trailing ``/v1``.

    vLLM serves models at ``/v1/models`` but tokenize at ``/tokenize`` (no
    ``/v1``), so we keep a bare root and append each path ourselves. Stripping a
    trailing ``/v1`` here means AIGW_VLLM_URL works whether it is set to the root
    or to the openai base.
    """
    root = os.environ.get("AIGW_VLLM_URL", _DEFAULT_VLLM_ROOT).rstrip("/")
    if root.endswith("/v1"):
        root = root[: -len("/v1")]
    return root


def _to_openai_tools(tools: Any) -> list[dict[str, Any]]:
    """Normalize tool schemas to OpenAI shape for /tokenize.

    Accepts either OpenAI tools (have a ``function`` key) or Anthropic tools
    (have ``input_schema``); anything else is skipped.
    """
    out: list[dict[str, Any]] = []
    if not isinstance(tools, list):
        return out
    for t in tools:
        if not isinstance(t, dict):
            continue
        if "function" in t:
            out.append(t)
        elif "input_schema" in t or "name" in t:
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": t.get("name", ""),
                        "description": t.get("description", ""),
                        "parameters": t.get("input_schema", {}),
                    },
                }
            )
    return out


def _flatten_content(content: Any) -> str:
    """Reduce message content (string, or a list of blocks) to plain text.

    Only the token total matters for counting, so content blocks (Anthropic
    shape, or OpenAI multimodal parts) are flattened to their text or a JSON
    dump.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                parts.append(block.get("text") or json.dumps(block))
            else:
                parts.append(str(block))
        return "\n".join(parts)
    return json.dumps(content)


def _messages_for_tokenize(data: dict[str, Any]) -> list[dict[str, Any]]:
    """OpenAI chat messages for counting, with all system content merged to the front.

    vLLM applies the chat template at /tokenize and rejects a system message that
    is not first ("System message must be at the beginning."). Real requests carry
    system content either as a separate ``system`` field (Anthropic shape) or as a
    system-role message anywhere in the list, so every system chunk is collected
    into one leading system message; the remaining messages keep their order.
    """
    system_parts: list[str] = []
    sys_field = data.get("system")
    if sys_field:
        system_parts.append(sys_field if isinstance(sys_field, str) else json.dumps(sys_field))
    rest: list[dict[str, Any]] = []
    for m in data.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role", "user")
        content = _flatten_content(m.get("content", ""))
        if role == "system":
            system_parts.append(content)
        else:
            rest.append({"role": role, "content": content})
    out: list[dict[str, Any]] = []
    if system_parts:
        out.append({"role": "system", "content": "\n\n".join(system_parts)})
    out.extend(rest)
    return out


class ContextGuard(CustomLogger):
    """Clamp an explicit max_tokens so the request fits the model context."""

    def __init__(self) -> None:
        super().__init__()
        self._ctx: int = 0
        self._model_id: str = ""
        self._probe_lock = asyncio.Lock()

    async def _probe_model(self) -> tuple[int, str]:
        """Fetch (max_model_len, model id) from vLLM /v1/models, cached once."""
        if self._ctx and self._model_id:
            return self._ctx, self._model_id
        async with self._probe_lock:
            if self._ctx and self._model_id:
                return self._ctx, self._model_id
            ctx, model_id = _FALLBACK_CTX, ""
            try:
                async with httpx.AsyncClient(timeout=5) as client:
                    r = await client.get(f"{_vllm_root()}/v1/models")
                    entry = r.json()["data"][0]
                    ctx = int(entry.get("max_model_len", _FALLBACK_CTX))
                    model_id = entry.get("id", "")
            except Exception as exc:
                log.warning("/v1/models probe failed (%s); using ctx=%d", exc, ctx)
            self._ctx, self._model_id = ctx, model_id
            return ctx, model_id

    async def _count_input(self, data: dict[str, Any], model_id: str) -> tuple[int, bool]:
        """Input token count as ``(count, exact)``.

        ``exact`` is True when vLLM /tokenize answered (its count matches the
        completion's prompt_tokens exactly, so the caller can clamp with a tiny
        margin). When /tokenize is unreachable, fall back to a deliberate
        overcount (full serialized request / 1.5 chars per token) flagged inexact,
        so the caller keeps a wide safety margin rather than risk an under-count
        that still overflows.
        """
        body: dict[str, Any] = {
            "model": model_id or data.get("model", ""),
            "messages": _messages_for_tokenize(data),
        }
        tools = _to_openai_tools(data.get("tools"))
        if tools:
            body["tools"] = tools
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.post(f"{_vllm_root()}/tokenize", json=body)
                if r.status_code == 200:
                    count = int(r.json().get("count", 0))
                    if count > 0:
                        return count, True
                    log.warning("/tokenize returned count<=0; using char estimate")
                else:
                    log.warning(
                        "/tokenize HTTP %d (%s); using char estimate",
                        r.status_code,
                        r.text[:200],
                    )
        except Exception as exc:
            log.warning("/tokenize failed (%s); using char estimate", exc)
        payload = json.dumps(data.get("messages") or "") + json.dumps(data.get("system") or "")
        payload += json.dumps(data.get("tools") or "")
        return int(len(payload) / 1.5), False

    async def _trim_messages_to_fit(
        self, data: dict[str, Any], ctx: int, margin: int, model_id: str
    ) -> tuple[list[dict[str, Any]], int]:
        """Drop oldest non-system messages until the prompt leaves room for output.

        Returns ``(new_messages, dropped)``. Keeps every system message and the
        most recent messages (always at least the last one). Used only when the
        input alone fills the window: trimming is the only local way to keep
        serving a full context, and it also unblocks /compact (which resends the
        whole conversation). Greedy by a chars/3 overcount, then verified exactly
        with /tokenize and tightened so the result is guaranteed to fit.
        """
        budget = ctx - margin - _RESERVE_OUTPUT
        msgs = [m for m in (data.get("messages") or []) if isinstance(m, dict)]
        systems = [m for m in msgs if m.get("role") == "system"]
        rest = [m for m in msgs if m.get("role") != "system"]
        if not rest:
            return msgs, 0

        base_chars = sum(len(_flatten_content(m.get("content", ""))) for m in systems)
        sys_field = data.get("system")
        if sys_field:
            base_chars += len(sys_field if isinstance(sys_field, str) else json.dumps(sys_field))
        base_est = base_chars // 3
        kept_rev: list[dict[str, Any]] = []
        acc = 0
        for m in reversed(rest):
            est = len(_flatten_content(m.get("content", ""))) // 3
            if kept_rev and base_est + acc + est > budget:
                break
            acc += est
            kept_rev.append(m)
        kept = list(reversed(kept_rev))

        # Verify exactly; the char estimate can be optimistic, so tighten until it
        # really fits (or only the last message remains).
        candidate = systems + kept
        for _ in range(6):
            probe = dict(data)
            probe["messages"] = candidate
            count, _exact = await self._count_input(probe, model_id)
            if count <= budget or len(kept) <= 1:
                break
            kept = kept[max(1, len(kept) // 10) :]
            candidate = systems + kept
        return candidate, len(rest) - len(kept)

    async def async_pre_call_hook(
        self,
        user_api_key_dict: Any,
        cache: Any,
        data: dict[str, Any],
        call_type: str,
    ) -> dict[str, Any]:
        # Only chat-shaped calls carry messages; leave everything else alone.
        if not isinstance(data, dict) or not data.get("messages"):
            return data
        # Omitted max_tokens: vLLM self-limits to the remaining context, so there
        # is no overflow to prevent and capping it would surprise the client.
        if data.get("max_tokens") is None:
            return data

        ctx, model_id = await self._probe_model()
        n_in, exact = await self._count_input(data, model_id)
        # An exact /tokenize count equals the completion's prompt_tokens, so a tiny
        # margin (EOS + off-by-one safety) is enough; the char fallback can be off,
        # so keep a wide one.
        margin = _EXACT_MARGIN if exact else max(256, ctx // 20)

        # If the input alone leaves no room for a usable response, clamping output
        # cannot help (even max_tokens=1 still overflows a full context). Trim the
        # oldest messages so the request fits, which also unblocks /compact.
        if ctx - n_in - margin < _MIN_USEFUL_OUTPUT and _trim_enabled():
            new_messages, dropped = await self._trim_messages_to_fit(data, ctx, margin, model_id)
            if dropped > 0:
                data["messages"] = new_messages
                n_in, exact = await self._count_input(data, model_id)
                margin = _EXACT_MARGIN if exact else max(256, ctx // 20)
                log.warning(
                    "input filled ctx=%d; dropped %d oldest message(s) to fit (input now ~%d)",
                    ctx,
                    dropped,
                    n_in,
                )

        # Clamp to the ACTUAL room left in the window (never above it, which the old
        # 1024 floor did and still overflowed a near-full context), the half-context
        # ceiling, and at least 1.
        room = ctx - n_in - margin
        requested = int(data["max_tokens"])
        new_max = max(1, min(requested, room, ctx // 2))
        if new_max < requested:
            if room < _MIN_USEFUL_OUTPUT:
                log.warning(
                    "input ~%d nearly fills ctx=%d; clamped max_tokens to %d (context "
                    "is almost full, the response will be short, compact the conversation)",
                    n_in,
                    ctx,
                    new_max,
                )
            else:
                log.info(
                    "clamped max_tokens %s -> %d (input ~%d, ctx %d)",
                    requested,
                    new_max,
                    n_in,
                    ctx,
                )
            data["max_tokens"] = new_max
        return data


proxy_handler_instance = ContextGuard()
