"""FastAPI app factory for the GB10 admin console.

Wires the hardened auth (:mod:`.auth`) + durable job runner (:mod:`.jobs`) and
the control-card routers. Unauthenticated requests to ``/`` get an inline
sign-in panel (never a dead redirect); the API is gated by ``auth.require``.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from sddc.admin_console import auth as _auth
from sddc.admin_console import host_gate as _host_gate
from sddc.admin_console import network_admin as _network_admin
from sddc.admin_console.jobs import JobRunner

logger = logging.getLogger(__name__)

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_SHELL_HTML = _STATIC_DIR / "shell.html"


def _signin_panel(error: str = "") -> str:
    """Branded sign-in page, in the site's paper/light design language."""
    err = f'<p class="login-error" role="alert">{error}</p>' if error else ""
    return f"""<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>GB10 Admin</title>
<link rel="stylesheet" href="/static/css/admin.css">
<style>
  .login-wrap{{min-height:100vh;display:grid;place-items:center;padding:1.5rem;
    background:radial-gradient(120% 80% at 50% -10%, #fffefb 0%, var(--color-bg-deep) 55%)}}
  .login-card{{width:100%;max-width:21rem;text-align:left}}
  .login-mark{{display:flex;align-items:center;gap:.55rem;margin-bottom:.35rem}}
  .login-dot{{width:.62rem;height:.62rem;border-radius:50%;
    background:var(--color-text-accent);box-shadow:0 0 0 3px #8b691422}}
  .login-name{{font-size:1.18rem;font-weight:700;letter-spacing:-.015em}}
  .login-sub{{color:var(--color-text-muted);font-size:.78rem;margin:0 0 1.4rem}}
  .login-label{{display:block;font-size:.72rem;font-weight:600;letter-spacing:.04em;
    text-transform:uppercase;color:var(--color-text-secondary);margin-bottom:.4rem}}
  .login-input{{width:100%;padding:.7rem .8rem;font:inherit;font-size:.95rem;
    color:var(--color-text-primary);background:var(--color-bg-raised);
    border:1px solid var(--color-border);border-radius:9px;outline:none;
    transition:border-color .15s,box-shadow .15s}}
  .login-input:focus{{border-color:var(--color-text-accent);
    box-shadow:0 0 0 3px #8b691422;background:var(--color-bg-surface)}}
  .login-btn{{width:100%;margin-top:1rem;padding:.7rem;font-size:.92rem;font-weight:600;
    border-radius:9px;cursor:pointer;background:var(--color-text-primary);
    color:var(--color-bg-surface);border:1px solid var(--color-text-primary);
    transition:opacity .15s}}
  .login-btn:hover{{opacity:.88}}
  .login-error{{margin:0 0 .9rem;padding:.5rem .7rem;font-size:.82rem;border-radius:8px;
    color:#9a1b14;background:var(--color-recording-bg);border:1px solid #f4caca}}
</style></head>
<body class="nd-page">
  <main class="login-wrap">
    <form class="settings-section login-card" method="post" action="/api/admin/authorize">
      <div class="login-mark"><span class="login-dot"></span><span class="login-name">GB10 Admin</span></div>
      <p class="login-sub">Appliance control plane</p>
      {err}
      <label class="login-label" for="pw">Admin password</label>
      <input class="login-input" id="pw" name="password" type="password"
             autofocus autocomplete="current-password" spellcheck="false">
      <button class="login-btn" type="submit">Sign in</button>
    </form>
  </main>
</body></html>"""


def _load_shell() -> str:
    try:
        return _SHELL_HTML.read_text(encoding="utf-8")
    except OSError:
        # Until the card UI is ported (C2a), a minimal authenticated landing.
        return (
            "<!doctype html><meta charset=utf-8><title>GB10 Admin</title>"
            "<h1>GB10 Admin</h1><p>Signed in. Control cards load here.</p>"
        )


async def _read_password(request: Request) -> str:
    ctype = request.headers.get("content-type", "")
    if "application/json" in ctype:
        try:
            body = await request.json()
            return str(body.get("password", ""))
        except ValueError, json.JSONDecodeError:
            return ""
    form = await request.form()
    return str(form.get("password", ""))


def build_app() -> FastAPI:
    app = FastAPI(title="GB10 Admin", docs_url=None, redoc_url=None, openapi_url=None)
    runner = JobRunner()
    require = _auth.require  # FastAPI gate dependency (401 unless signed in)
    app.state.jobs = runner

    if _STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    @app.get("/healthz")
    async def _healthz() -> JSONResponse:
        return JSONResponse({"ok": True, "surface": "gb10-admin"})

    @app.get("/")
    async def _root(request: Request) -> HTMLResponse:
        body = _load_shell() if _auth.signed_in(request) else _signin_panel()
        return HTMLResponse(body, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/authorize")
    async def _authorize(request: Request):  # type: ignore[no-untyped-def]
        password = await _read_password(request)
        wants_json = "application/json" in request.headers.get("content-type", "")
        if not _auth.verify_password(password):
            if wants_json:
                return JSONResponse({"error": "bad_password"}, status_code=401)
            return HTMLResponse(_signin_panel("Incorrect password."), status_code=401)
        if wants_json:
            resp = JSONResponse({"ok": True})
        else:
            resp = HTMLResponse('<!doctype html><meta http-equiv="refresh" content="0;url=/">ok')
        _auth.set_session_cookie(resp)
        # Proving admin here also grants the caller's IP network admin (NAT + SSH)
        # via the net daemon's loopback ipset endpoint. Best-effort and SEPARATE
        # from the cookie: it never fails the login, and it is not an auth
        # predicate (see network_admin + auth.signed_in).
        client_ip = request.client.host if request.client else None
        _network_admin.grant(client_ip)
        return resp

    @app.post("/api/admin/logout")
    async def _logout(request: Request) -> JSONResponse:
        resp = JSONResponse({"ok": True})
        _auth.clear_session_cookie(resp)
        # Drop the network-admin grant with the web session so it cannot outlive
        # the cookie. Best-effort; never fails the logout.
        client_ip = request.client.host if request.client else None
        _network_admin.revoke(client_ip)
        return resp

    @app.get("/api/admin/session")
    async def _session(request: Request) -> JSONResponse:
        return JSONResponse({"signed_in": _auth.signed_in(request)})

    # Job substrate (list / status / log-tail) used by every control card.
    from sddc.admin_console.routes import client_metrics as _client_metrics_routes
    from sddc.admin_console.routes import control as _control_routes
    from sddc.admin_console.routes import gpu as _gpu_routes
    from sddc.admin_console.routes import host as _host_routes
    from sddc.admin_console.routes import jobs as _jobs_routes
    from sddc.admin_console.routes import k3s_view as _k3s_view_routes
    from sddc.admin_console.routes import observability as _obs_routes
    from sddc.admin_console.routes import ppt as _ppt_routes
    from sddc.admin_console.routes import provision as _provision_routes
    from sddc.admin_console.routes import radio as _radio_routes
    from sddc.admin_console.routes import remote as _remote_routes
    from sddc.admin_console.routes import system as _system_routes
    from sddc.admin_console.routes import update as _update_routes
    from sddc.admin_console.routes import versions as _versions_routes
    from sddc.admin_console.routes import wan_proxy as _wan_proxy_routes
    from sddc.admin_console.routes import warp_proxy as _warp_proxy_routes

    _jobs_routes.register(app, require, runner)
    _host_routes.register(app, require, runner)
    _client_metrics_routes.register(app, require, runner)
    _gpu_routes.register(app, require, runner)
    _control_routes.register(app, require, runner)
    _k3s_view_routes.register(app, require, runner)
    _ppt_routes.register(app, require, runner)
    _obs_routes.register(app, require, runner)
    _system_routes.register(app, require, runner)
    _radio_routes.register(app, require, runner)
    _provision_routes.register(app, require, runner)
    _remote_routes.register(app, require, runner)
    _versions_routes.register(app, require, runner)
    _update_routes.register(app, require, runner)
    _wan_proxy_routes.register(app, require, runner)
    # WARP egress is wgcf, driven by the meeting-scribe net daemon. The console
    # reverse-proxies /api/admin/warp/* there (mirrors wan_proxy); there is no
    # native WARP route anymore (the old Zero Trust warp-cli card is gone).
    _warp_proxy_routes.register(app, require, runner)

    @app.middleware("http")
    async def _host_applicability(request: Request, call_next):  # type: ignore[no-untyped-def]
        # A gb10-only route is refused server-side on a non-gb10 host, so a
        # hidden card cannot be reached by direct HTTP. Runs before the route's
        # auth dependency: an appliance capability that does not exist here is a
        # host fact, not a secret, and refusing early keeps job creation off the
        # table. Host-neutral routes (k3s/system/security/jobs/host-profile) pass
        # through and hit their own cookie gate as before.
        if not _host_gate.is_gb10_host() and _host_gate.is_gb10_only_path(request.url.path):
            return JSONResponse(
                {
                    "error": "host_unavailable",
                    "profile": _host_gate.console_profile(),
                    "detail": "this control is only available on the gb10 appliance",
                },
                status_code=403,
            )
        return await call_next(request)

    return app
