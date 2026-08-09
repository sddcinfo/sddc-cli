"""Local Qwen3.6 client for the repo audit - priority-10, P1-safe.

Ported from autoswe's ``source_index/llm.py``. The backend is now the oMLX
server on the MacBook Pro, reached through its Caddy TLS front on :8443 with a
bearer token; the GB10 k3s vLLM this used to call is being retired. All
summarization goes through here at ``priority=10`` (the deferable lane a vLLM
honours) with a metrics-based defer wherever the backend still reports metrics.
Thinking is disabled: this is mechanical classification, not reasoning.

Two rules shape the credential handling. The bearer belongs to the pinned origin
only, so an override URL never receives it; and it never rides plain http nor
follows a redirect, so a downgraded or redirected backend fails loudly instead
of leaking the token to whatever answered.

The audit must keep working when the backend is down (it is a laptop: lid shut,
asleep, or off the LAN). :func:`backend_available` lets the scanner fall back to
the regex tier and mark AI findings ``pending`` rather than fail. We never
auto-start the model.
"""

from __future__ import annotations

import functools
import json
import os
import re
import ssl
import time
import urllib.request
from pathlib import Path

from sddc import creds
from sddc.output import SddcError

# The oMLX server behind its Caddy TLS front, pinned the way the old ClusterIP
# was: one fixed origin, resolved without discovery or a localhost guess. Both
# the bearer and the CA below are bound to exactly this origin.
OMLX_URL = "https://192.168.6.10:8443"


@functools.lru_cache(maxsize=1)
def _base() -> str:
    """Resolve the backend base URL once per process.

    Priority: an explicit ``SDDC_AUDIT_VLLM_URL`` override (a port-forward, or a
    vLLM kept around for comparison), else the pinned oMLX origin.
    """
    env = os.environ.get("SDDC_AUDIT_VLLM_URL")
    if env:
        return env.rstrip("/")
    return OMLX_URL


def vllm_url() -> str:
    return f"{_base()}/v1/chat/completions"


def models_url() -> str:
    return f"{_base()}/v1/models"


def metrics_url() -> str:
    return f"{_base()}/metrics"


def _ca_file() -> Path:
    """The CA that signs the oMLX front's certificate, kept in the state repo."""
    try:
        root = creds.state_root()
    except creds.CredsError as exc:
        raise SddcError(f"cannot locate the SDDC state repo for the oMLX CA ({exc}); set SDDC_STATE_DIR") from exc
    return root / "config" / "omlx-ca.pem"


def _tls_context(base: str) -> ssl.SSLContext | None:
    """Trust anchor for ``base``, or None for plain system trust.

    The pinned origin verifies against our own CA and refuses to run without it:
    dropping verification would hand the bearer to anything answering on that
    address. An override URL may name a CA via ``SDDC_AUDIT_VLLM_CA``.
    """
    if base == OMLX_URL:
        ca = _ca_file()
        if not ca.is_file():
            raise SddcError(
                f"oMLX CA bundle not found at {ca}: copy the Caddy root CA there. "
                "The audit never falls back to an unverified TLS session."
            )
        return ssl.create_default_context(cafile=str(ca))
    ca_env = os.environ.get("SDDC_AUDIT_VLLM_CA")
    if not ca_env:
        return None
    if not Path(ca_env).is_file():
        raise SddcError(f"SDDC_AUDIT_VLLM_CA points at a missing file: {ca_env}")
    return ssl.create_default_context(cafile=ca_env)


def _bearer(base: str) -> str | None:
    """The credential for ``base``, or None.

    ``OMLX_API_KEY`` is scoped to the pinned origin. Pointing the audit somewhere
    else must not carry that token along, so an override URL authenticates only
    with its own ``SDDC_AUDIT_VLLM_TOKEN`` (unset by default).
    """
    if base == OMLX_URL:
        return os.environ.get("OMLX_API_KEY") or None
    return os.environ.get("SDDC_AUDIT_VLLM_TOKEN") or None


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Turn every 3xx into an error.

    urllib's default handler replays the request, Authorization header included,
    at whatever URL the server names: another host, or plain http. A backend that
    redirects us is misconfigured or hostile, so stop rather than follow.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SddcError(
            f"backend answered HTTP {code} redirecting to {newurl}; the audit client refuses redirects "
            "so a credential can never follow one off-origin or onto plain http"
        )


def _opener(ctx: ssl.SSLContext | None) -> urllib.request.OpenerDirector:
    """Opener carrying the no-redirect handler and, when pinned, our CA.

    Assembled by hand because ``urlopen(context=...)`` builds an opener that
    still follows redirects.
    """
    handlers: list[urllib.request.BaseHandler] = [_RefuseRedirects()]
    if ctx is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    return urllib.request.build_opener(*handlers)


def _open(url: str, *, data: bytes | None = None, method: str = "GET", timeout: float):
    """One hardened request: origin-bound bearer, pinned CA, no redirects."""
    base = _base()
    bearer = _bearer(base)
    headers: dict[str, str] = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if bearer:
        # Checked before any socket is opened: a token on the wire in the clear
        # is already spent, and no amount of downstream handling takes it back.
        if not url.lower().startswith("https://"):
            raise SddcError(
                f"refusing to send a bearer token over plain http to {url}: "
                "use an https backend, or clear the token env var for this run"
            )
        headers["Authorization"] = f"Bearer {bearer}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    return _opener(_tls_context(base)).open(req, timeout=timeout)


def _get_json(url: str, timeout: float):
    with _open(url, timeout=timeout) as r:
        return json.loads(r.read())


PRIORITY = 10  # deferable lane; real-time translate/ASR/TTS preempts
# The defer ceiling: wait_until_idle holds a new call once this many are already
# running. 8 matches the audit's default client concurrency and is the MacBook's
# proven envelope for oMLX: pushing it wider has wedged Metal, which costs a
# physical reboot. Raise it only against a backend measured to take more (a vLLM
# override), via env.
MAX_NUM_SEQS = max(1, int(os.environ.get("SDDC_AUDIT_VLLM_MAX_SEQS", "8")))
# Per-call request timeout. 150s was tried and regressed (more timeouts, fewer
# recoveries) - under the heavy classification prompt some legitimate calls need
# 150-300s, so keep 300 to recover them. The real fix for the slow/dropped cohort
# is a leaner prompt/schema, not a shorter timeout. Override via env.
_CHAT_TIMEOUT = max(30, int(os.environ.get("SDDC_AUDIT_CHAT_TIMEOUT", "300")))
DEFER_SLEEP_S = 5
DEFER_MAX_WAIT_S = 600
_FALLBACK_MODEL = "Jundot--Qwen3.6-35B-A3B-oQ4e-mtp"
# The oMLX server hosts several models at once (a VL model, Laguna-S), and its
# /v1/models order is not a contract, so pick the chat model by name.
_CHAT_FAMILY = "qwen3.6-35b-a3b"
_PREFERRED_BUILD = "oq4e"


def _model_rank(model: str) -> int:
    """Preference order for a served model id, lower wins."""
    low = model.lower()
    if "vl" in re.split(r"[^a-z0-9.]+", low):
        return 3  # vision model, wrong tool for file classification
    if _CHAT_FAMILY in low:
        return 0 if _PREFERRED_BUILD in low else 1
    return 2


def _select_model(entries) -> str | None:
    """Pick one id out of a /v1/models payload, deterministically."""
    try:
        ids = [e["id"] for e in entries if isinstance(e, dict) and isinstance(e.get("id"), str)]
    except TypeError:
        return None
    if not ids:
        return None
    # Ties keep the server's listed order, so the choice never depends on which
    # equally-ranked model the backend happened to load first.
    ranked = sorted(enumerate(ids), key=lambda pair: (_model_rank(pair[1]), pair[0]))
    return ranked[0][1]


def model_id() -> str:
    try:
        data = _get_json(models_url(), 5)
        picked = _select_model(data.get("data") or [])
    except SddcError:
        raise
    except Exception:
        picked = None
    return picked or _FALLBACK_MODEL


def backend_available() -> bool:
    try:
        data = _get_json(models_url(), 4)
        return bool(data.get("data"))
    except SddcError:
        raise
    except Exception:
        return False


_RUNNING_METRIC = "vllm:num_requests_running"
_WAITING_METRIC = "vllm:num_requests_waiting"


def _metrics_snapshot() -> tuple[float, float] | None:
    """``(running, waiting)`` from the backend, or None when there is no signal.

    None is the normal case against oMLX: its front answers 404 for /metrics. A
    vLLM behind an override URL still reports, and still gets deferred for.
    """
    try:
        with _open(metrics_url(), timeout=3) as r:
            body = r.read().decode()
    except SddcError:
        raise
    except Exception:
        return None
    values = {_RUNNING_METRIC: 0.0, _WAITING_METRIC: 0.0}
    found = False
    for line in body.splitlines():
        for name in values:
            if not (line.startswith(name + "{") or line.startswith(name + " ")):
                continue
            try:
                values[name] = float(line.rsplit(" ", 1)[1])
            except ValueError, IndexError:
                continue
            found = True
    if not found:
        return None
    return values[_RUNNING_METRIC], values[_WAITING_METRIC]


def has_slack() -> bool:
    """One-shot, non-blocking version of :func:`wait_until_idle`'s idle test:
    True when the backend has capacity right now (nothing queued and running
    below the seq cap). A deferable batch caller can check this and skip its whole
    run when another workload owns the GPU, rather than blocking up to
    ``DEFER_MAX_WAIT_S`` per call.

    No metrics (oMLX, or a backend that is simply down) means no defer signal, so
    we proceed under the hard ``MAX_NUM_SEQS`` cap the callers already size
    themselves to. The missing signal never counts as spare capacity: this
    function only ever holds work back, it cannot widen anything."""
    snap = _metrics_snapshot()
    if snap is None:
        return True
    running, waiting = snap
    return waiting == 0 and running < MAX_NUM_SEQS


def wait_until_idle() -> None:
    """Defer until the backend has slack: no waiting requests and running below
    the seq cap. Bounded; if it never clears we proceed anyway (priority-10 means
    a scheduler that honours it still preempts us). A backend with no metrics
    returns immediately, it never spins here."""
    waited = 0
    while waited < DEFER_MAX_WAIT_S:
        if has_slack():
            return
        time.sleep(DEFER_SLEEP_S)
        waited += DEFER_SLEEP_S


def chat(prompt: str, *, max_tokens: int = 8000, temperature: float = 0.1, timeout: int = _CHAT_TIMEOUT) -> str:
    """One serial priority-10 completion. Defers first if the backend is busy.

    Thinking is DISABLED: mechanical metadata, not reasoning (≈4.5× faster and
    avoids reasoning tokens truncating the JSON answer). Returns ``""`` (never
    None) so callers parse safely; a length-truncated answer surfaces as an
    empty/short parse → retry.
    """
    wait_until_idle()
    body = {
        "model": model_id(),
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": temperature,
        "priority": PRIORITY,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    with _open(vllm_url(), data=json.dumps(body).encode(), method="POST", timeout=timeout) as r:
        resp = json.loads(r.read())
    msg = resp["choices"][0]["message"]
    return msg.get("content") or ""
