#!/usr/bin/env python3
"""Self-contained Redfish Prometheus exporter (stdlib only).

Runs in K8s as a ConfigMap-mounted script on python:3.14-slim. BMC APIs
are slow and rate-limit easily, so collection is split into two cached
profiles served on separate paths:

  /metrics/health     power / thermal / fan      (cache TTL 30s)
  /metrics/inventory   PSU / drive-SMART / BIOS-FW (cache TTL 900s)

Prometheus scrapes each path on its own interval (see the two
ServiceMonitors) so the BMCs are never hammered and operator console
access is unaffected during incidents. Node list: /config/nodes.json
(accepts "ip" or legacy "console_ip"); credentials: REDFISH_AUTH env.
"""

import base64
import json
import os
import signal
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib import request

CONFIG_FILE = os.environ.get("CONFIG_FILE", "/config/nodes.json")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "9220"))
HEALTH_TTL = int(os.environ.get("HEALTH_TTL", "30"))
INVENTORY_TTL = int(os.environ.get("INVENTORY_TTL", "900"))


def load_nodes():
    try:
        with open(CONFIG_FILE) as f:
            data = json.load(f)
        return data.get("nodes", [])
    except (FileNotFoundError, json.JSONDecodeError) as e:
        print(f"Error loading nodes config: {e}", file=sys.stderr)
        return []


def node_ip(node):
    return node.get("ip") or node.get("console_ip") or ""


def get_auth_header():
    auth = os.environ.get("REDFISH_AUTH", "")
    if not auth:
        return None
    return "Basic " + base64.b64encode(auth.encode()).decode()


def redfish_get(ip, path, auth_header, timeout=15):
    url = f"https://{ip}{path}"
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = request.Request(url)
    if auth_header:
        req.add_header("Authorization", auth_header)
    req.add_header("Accept", "application/json")
    try:
        with request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        print(f"Redfish GET {url}: {e}", file=sys.stderr)
        return None


def _hdr(lines, name, typ, help_text):
    lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} {typ}")


def collect_health(nodes, auth_header):
    lines = []
    _hdr(lines, "redfish_temperature_celsius", "gauge", "Temperature sensor reading")
    _hdr(lines, "redfish_fan_speed_rpm", "gauge", "Fan speed reading")
    # Power draw intentionally NOT exported: these Supermicro BMCs return
    # the 129100401 "unavailable" sentinel via Redfish and expose no
    # IPMI DCMI - there is no valid power source on this hardware.
    _hdr(lines, "redfish_scrape_success", "gauge", "Whether the health scrape succeeded")
    _hdr(lines, "redfish_scrape_duration_seconds", "gauge", "Time to scrape node health")
    lines.append("")
    for node in nodes:
        hostname = node.get("hostname", "unknown")
        ip = node_ip(node)
        if not ip:
            continue
        start = time.time()
        thermal = redfish_get(ip, "/redfish/v1/Chassis/1/Thermal", auth_header)
        duration = time.time() - start
        success = 1 if thermal is not None else 0
        lines.append(f'redfish_scrape_success{{node="{hostname}"}} {success}')
        lines.append(f'redfish_scrape_duration_seconds{{node="{hostname}"}} {duration:.3f}')
        for t in (thermal or {}).get("Temperatures", []) if thermal else []:
            name = t.get("Name", "Unknown").replace('"', '\\"')
            pctx = t.get("PhysicalContext", "Unknown").lower()
            health = (t.get("Status") or {}).get("Health", "Unknown")
            reading = t.get("ReadingCelsius")
            if reading is not None:
                lines.append(
                    f'redfish_temperature_celsius{{node="{hostname}",sensor="{name}",'
                    f'context="{pctx}",health="{health}"}} {reading}'
                )
        for fan in (thermal or {}).get("Fans", []) if thermal else []:
            name = fan.get("Name", "Unknown").replace('"', '\\"')
            health = (fan.get("Status") or {}).get("Health", "Unknown")
            reading = fan.get("Reading")
            if reading is not None:
                lines.append(f'redfish_fan_speed_rpm{{node="{hostname}",fan="{name}",health="{health}"}} {reading}')
    return "\n".join(lines) + "\n"


def collect_inventory(nodes, auth_header):
    lines = []
    _hdr(lines, "redfish_psu_health", "gauge", "PSU health (1=OK,0.5=Warning,0=Critical)")
    _hdr(lines, "redfish_drive_predicted_media_life_left_percent", "gauge", "SSD media life left %")
    _hdr(lines, "redfish_drive_health", "gauge", "Drive health (1=OK,0.5=Warning,0=Critical)")
    _hdr(lines, "redfish_bios_info", "gauge", "BIOS/firmware version info (always 1)")
    _hdr(lines, "redfish_inventory_scrape_success", "gauge", "Whether the inventory scrape succeeded")
    lines.append("")

    def health_val(status):
        h = (status or {}).get("Health", "Unknown")
        return {"OK": 1, "Warning": 0.5, "Critical": 0}.get(h, -1)

    for node in nodes:
        hostname = node.get("hostname", "unknown")
        ip = node_ip(node)
        if not ip:
            continue
        power = redfish_get(ip, "/redfish/v1/Chassis/1/Power", auth_header)
        ok = 1 if power is not None else 0
        lines.append(f'redfish_inventory_scrape_success{{node="{hostname}"}} {ok}')
        for psu in (power or {}).get("PowerSupplies", []) if power else []:
            name = psu.get("Name", "PSU").replace('"', '\\"')
            lines.append(f'redfish_psu_health{{node="{hostname}",psu="{name}"}} {health_val(psu.get("Status"))}')
        coll = redfish_get(ip, "/redfish/v1/Systems/1/Storage", auth_header)
        for m in (coll or {}).get("Members", []) if coll else []:
            st = redfish_get(ip, m.get("@odata.id", ""), auth_header)
            for d in (st or {}).get("Drives", []) if st else []:
                drv = redfish_get(ip, d.get("@odata.id", ""), auth_header)
                if not drv:
                    continue
                name = (drv.get("Name") or "drive").replace('"', '\\"')
                lines.append(
                    f'redfish_drive_health{{node="{hostname}",drive="{name}"}} {health_val(drv.get("Status"))}'
                )
                life = drv.get("PredictedMediaLifeLeftPercent")
                if life is not None:
                    lines.append(
                        f'redfish_drive_predicted_media_life_left_percent{{node="{hostname}",drive="{name}"}} {life}'
                    )
        sysd = redfish_get(ip, "/redfish/v1/Systems/1", auth_header)
        if sysd:
            bios = (sysd.get("BiosVersion") or "unknown").replace('"', '\\"')
            lines.append(f'redfish_bios_info{{node="{hostname}",bios_version="{bios}"}} 1')
    return "\n".join(lines) + "\n"


class Cache:
    def __init__(self, fn, ttl):
        self.fn = fn
        self.ttl = ttl
        self.body = ""
        self.at = 0.0

    def get(self, nodes, auth):
        now = time.time()
        if now - self.at > self.ttl:
            self.body = self.fn(nodes, auth)
            self.at = now
        return self.body


STATE = {"nodes": [], "auth": None}
HEALTH = Cache(collect_health, HEALTH_TTL)
INVENTORY = Cache(collect_inventory, INVENTORY_TTL)


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/metrics/health", "/metrics"):
            self._send(200, HEALTH.get(STATE["nodes"], STATE["auth"]))
        elif self.path == "/metrics/inventory":
            self._send(200, INVENTORY.get(STATE["nodes"], STATE["auth"]))
        elif self.path in ("/", "/healthz", "/health"):
            self._send(200, "OK\n")
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, fmt, *args):
        pass


def main():
    STATE["nodes"] = load_nodes()
    STATE["auth"] = get_auth_header()
    if not STATE["nodes"]:
        print("WARNING: no nodes configured", file=sys.stderr)
    server = HTTPServer(("0.0.0.0", LISTEN_PORT), Handler)
    print(
        f"Redfish exporter on :{LISTEN_PORT} - {len(STATE['nodes'])} nodes "
        f"(health TTL {HEALTH_TTL}s, inventory TTL {INVENTORY_TTL}s)"
    )

    def shutdown(signum, frame):
        server.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    server.serve_forever()


if __name__ == "__main__":
    main()
