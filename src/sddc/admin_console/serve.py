"""Run the GB10 admin console under uvicorn with TLS.

Bound to ``0.0.0.0:4443`` (firewall drops :4443 on the WAN, so it is reachable
over the AP / wired LAN only). systemd is the process manager, so uvicorn keeps
its own signal handling; no dual-listener / freebind dance is needed since
``0.0.0.0`` binds regardless of whether the AP IP is up yet.
"""

from __future__ import annotations

import os

DEFAULT_PORT = 4443
DEFAULT_HOST = "0.0.0.0"


def run() -> None:
    """Entry point for the systemd unit (``-m sddc.admin_console.serve``)."""
    import uvicorn

    from sddc.admin_console.app import build_app
    from sddc.admin_console.auth import load_or_create_secret
    from sddc.admin_console.tls import ensure_certs

    # Ensure the credential + TLS exist even on a first cold start.
    load_or_create_secret()
    cert, key = ensure_certs()

    port = int(os.environ.get("SDDC_ADMIN_PORT", DEFAULT_PORT))
    host = os.environ.get("SDDC_ADMIN_HOST", DEFAULT_HOST)
    uvicorn.run(
        build_app(),
        host=host,
        port=port,
        ssl_certfile=str(cert),
        ssl_keyfile=str(key),
        log_level="info",
        access_log=False,
        # Bound the graceful shutdown so a restart can never hang on an open SSE
        # stream or a `journalctl -f` log tail. Without this, uvicorn waits
        # indefinitely for those connections to close ("Waiting for connections
        # to close") and systemd has to SIGKILL minutes later, leaving :4443
        # (the management plane) down. 10s lets in-flight short requests finish.
        timeout_graceful_shutdown=10,
    )


if __name__ == "__main__":
    run()
