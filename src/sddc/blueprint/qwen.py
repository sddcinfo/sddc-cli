"""Local-Qwen httpx client for the blueprint authoring loop.

Ported from scripts/phase3/prompt_ablation.py (the existing pattern).
Reuses the same chat_template_kwargs={'enable_thinking': bool} knob
and `</think>` strip. NO MCP - direct httpx to localhost:8010.
"""

from __future__ import annotations

import dataclasses
import time
from typing import Any

import httpx

from sddc.output import SddcError

DEFAULT_URL = "http://localhost:8010"
DEFAULT_TIMEOUT = 300


class QwenError(SddcError):
    """Local Qwen call failure with a stable shape."""


@dataclasses.dataclass
class QwenResponse:
    content: str
    latency_ms: float
    truncated: bool
    raw: dict[str, Any]


def resolve_model_id(url: str = DEFAULT_URL, timeout: int = 10) -> str:
    """Probe /v1/models to discover the served model id."""
    try:
        resp = httpx.get(f"{url.rstrip('/')}/v1/models", timeout=timeout)
        resp.raise_for_status()
        data = resp.json().get("data") or []
        if not data:
            raise QwenError(f"local Qwen has no models loaded at {url}")
        return data[0]["id"]
    except httpx.HTTPError as e:
        raise QwenError(f"local Qwen unreachable at {url}: {e}") from e


def warmup(url: str = DEFAULT_URL, *, max_wait_s: int = 480, poll_s: int = 15) -> str:
    """Poll /v1/models until a model is loaded. ~7-min cold-boot per project memory.

    Returns the resolved model id; raises QwenError on overall timeout.
    """
    deadline = time.monotonic() + max_wait_s
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            return resolve_model_id(url, timeout=poll_s)
        except QwenError as e:
            last_err = e
            time.sleep(poll_s)
    raise QwenError(f"local Qwen warmup exceeded {max_wait_s}s: {last_err}")


def chat(
    *,
    url: str = DEFAULT_URL,
    model_id: str | None = None,
    system: str,
    user: str,
    reasoning: bool,
    max_tokens: int | None = None,
    temperature: float = 0.0,
    timeout: int = DEFAULT_TIMEOUT,
) -> QwenResponse:
    """One chat completion against local Qwen. Strips `</think>` framing.

    `reasoning=True` enables thinking mode and gets a much larger
    max_tokens budget by default (12k) since the <think> block can
    consume hundreds of tokens before the final answer.
    """
    effective_max = max_tokens if max_tokens is not None else (12288 if reasoning else 4096)
    if model_id is None:
        model_id = resolve_model_id(url, timeout=10)
    payload = {
        "model": model_id,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": effective_max,
        "temperature": temperature,
        "chat_template_kwargs": {"enable_thinking": reasoning},
    }
    t0 = time.monotonic()
    try:
        resp = httpx.post(f"{url.rstrip('/')}/v1/chat/completions", json=payload, timeout=timeout)
    except httpx.HTTPError as e:
        raise QwenError(f"local Qwen request failed: {e}") from e
    latency_ms = (time.monotonic() - t0) * 1000
    if resp.status_code != 200:
        raise QwenError(f"local Qwen HTTP {resp.status_code}: {resp.text[:500]}")
    raw = resp.json()
    msg = raw["choices"][0]["message"]
    content = msg.get("content") or (msg.get("reasoning") or "").strip()
    if "</think>" in content:
        content = content.split("</think>", 1)[-1].strip()
    finish = raw["choices"][0].get("finish_reason", "")
    truncated = finish == "length"
    return QwenResponse(content=content.strip(), latency_ms=latency_ms, truncated=truncated, raw=raw)
