"""Incus CLI and REST API wrapper."""

import json
import os
import ssl
import subprocess
import time
from urllib import error, request


def get_ssl_context():
    """Create SSL context with Incus client certificate."""
    cert_path = os.path.expanduser("~/.config/incus/client.crt")
    key_path = os.path.expanduser("~/.config/incus/client.key")

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.load_cert_chain(cert_path, key_path)
    return ctx


def incus_api(node_ip, path, method="GET", payload=None, port=None, timeout=60):
    """Make Incus REST API request with TLS client cert."""
    if port is None:
        try:
            from sddc.config import load_cluster_config

            port = load_cluster_config().get("incus", {}).get("api_port", 8443)
        except Exception:
            port = 8443
    url = f"https://{node_ip}:{port}{path}"
    headers = {"Content-Type": "application/json"}

    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")

    req = request.Request(url, headers=headers, method=method, data=data)
    ctx = get_ssl_context()

    try:
        with request.urlopen(req, context=ctx, timeout=timeout) as response:
            body = response.read().decode("utf-8")
            return json.loads(body) if body else {}
    except error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8")
        except Exception:
            pass
        import sys

        print(f"  API {method} {path}: HTTP {e.code}: {body[:300]}", file=sys.stderr)
        return None
    except Exception as e:
        import sys

        print(f"  API {method} {path}: {e}", file=sys.stderr)
        return None


def wait_for_operation(node_ip, operation_url, timeout=120):
    """Wait for an async Incus operation to complete."""
    if not operation_url:
        return True

    wait_url = f"{operation_url}/wait"
    deadline = time.time() + timeout

    while time.time() < deadline:
        result = incus_api(node_ip, wait_url)
        if result is None:
            time.sleep(2)
            continue

        status = result.get("metadata", {}).get("status", "")
        if status == "Success":
            return True
        elif status in ("Failure", "Cancelled"):
            return False
        time.sleep(2)

    return False


def incus_cmd(args, description="", check=True, timeout=30, stdin_data=None):
    """Run an incus CLI command. Returns (success, stdout, stderr)."""
    cmd = ["incus"] + args
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            input=stdin_data,
        )
        return result.returncode == 0, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return False, "", f"Command timed out after {timeout}s"
    except FileNotFoundError:
        return False, "", "incus binary not found on PATH"
    except OSError as e:
        # subprocess can raise OSError for permission / fd / pipe issues -
        # narrower than `Exception` so KeyboardInterrupt and SystemExit
        # propagate as the operator expects.
        return False, "", f"OS error invoking incus: {e}"
