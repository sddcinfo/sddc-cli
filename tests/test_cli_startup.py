"""CLI startup cost guards.

The Cloudflare SDK (pydantic V1 compat shim) is ~83ms to import and is needed
only when a command actually makes a Cloudflare API call. Importing `sddc.cli`
(which every `sddc` invocation does, including `sddc --help` and `sddc power
status`) must NOT pull it. The SDK build is deferred into CFClient.sdk /
CloudflareClient.sdk.
"""

from __future__ import annotations

import subprocess
import sys


def test_cli_import_does_not_pull_cloudflare_sdk():
    # Checked in a clean subprocess: the SDK may already sit in this test
    # process's sys.modules from another test.
    probe = "import sys, sddc.cli; raise SystemExit(0 if 'cloudflare' not in sys.modules else 1)"
    r = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert r.returncode == 0, f"cloudflare SDK was imported at sddc.cli load:\n{r.stderr}"


def test_cloudflare_package_still_imports_without_sdk():
    # The package + its re-exports import fine; only the actual SDK client build
    # is deferred.
    probe = "from sddc.cloudflare import CFClient, CloudflareError, get_cloudflare_client"
    r = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
