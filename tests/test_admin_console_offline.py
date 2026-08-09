"""Offline guard: the admin console must make NO external network calls.

A provisioned GB10 runs fully offline, so the browser-shipped assets and the route
handlers may only reference loopback/same-origin hosts. This scans for `http(s)://`
URLs in network-bearing positions and fails on any host outside a narrow allowlist.

To avoid false positives it strips comments (JS/CSS `/* */` + `//`, Python `#` and
docstrings) first, so example URLs in banners/docs do not trip it (e.g. the
`https://tailwindcss.com` banner in the vendored `admin.css`, or `warp.py`'s
docstring describing the external call it no longer makes), and it ignores
template/same-origin URLs built from `location.hostname` / `${...}`.
"""

from __future__ import annotations

import re
from pathlib import Path

_CONSOLE = Path(__file__).resolve().parents[1] / "src" / "sddc" / "admin_console"

# The only hosts a fully-offline appliance may reference at runtime (port-stripped).
# www.w3.org is the SVG/XML *namespace* identifier (xmlns=...); browsers never
# fetch it, so it is not a runtime network dependency.
_ALLOWED = {"127.0.0.1", "localhost", "10.42.0.1", "www.w3.org"}

_URL = re.compile(r"https?://([^/\s\"'`)]+)", re.IGNORECASE)


def _strip_c_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return re.sub(r"(^|[\s;{}])//[^\n]*", r"\1", text)


def _strip_py_comments(text: str) -> str:
    text = re.sub(r'"""(?:.|\n)*?"""', "", text)
    text = re.sub(r"'''(?:.|\n)*?'''", "", text)
    return re.sub(r"(?m)#.*$", "", text)


def _external_hosts(text: str) -> set[str]:
    hosts = set()
    for m in _URL.finditer(text):
        host = m.group(1).lower()
        # Same-origin / dynamically-built URLs (location.hostname, ${...}) are local.
        if "$" in host or "{" in host or "location" in host:
            continue
        host = host.split(":", 1)[0]  # strip :port (127.0.0.1:3030 -> 127.0.0.1)
        if host not in _ALLOWED:
            hosts.add(host)
    return hosts


def _violations() -> dict[Path, set[str]]:
    bad: dict[Path, set[str]] = {}
    for p in sorted((_CONSOLE / "static").rglob("*")):
        if p.suffix in (".js", ".css"):
            hosts = _external_hosts(_strip_c_comments(p.read_text(encoding="utf-8")))
        elif p.suffix == ".html":
            hosts = _external_hosts(p.read_text(encoding="utf-8"))
        else:
            continue
        if hosts:
            bad[p] = hosts
    for p in [_CONSOLE / "app.py", *sorted((_CONSOLE / "routes").glob("*.py"))]:
        hosts = _external_hosts(_strip_py_comments(p.read_text(encoding="utf-8")))
        if hosts:
            bad[p] = hosts
    return bad


def test_admin_console_makes_no_external_calls() -> None:
    bad = _violations()
    assert not bad, "external (offline-breaking) URLs found:\n" + "\n".join(
        f"  {p.relative_to(_CONSOLE)}: {sorted(h)}" for p, h in bad.items()
    )
