"""Redfish HTTP client + vendor discovery - the stable tool-layer surface
that blueprint plugins and CLI commands both consume.

Plugins under sddc.blueprint.plugins.* may import this module; they may not
import sddc.commands.* (Click-shaped). See the blueprint plan and the
Phase 0 contract tests under blueprints/tests/contract/.
"""

import base64
import enum
import json
import ssl
import time
from urllib import error, request


class RedfishError(Exception):
    """Base exception for Redfish operations."""


class RedfishConnectionError(RedfishError):
    """Connection-level failures (timeout, refused, DNS)."""


class RedfishAuthError(RedfishError):
    """Authentication failures (401, 403)."""


class RedfishHTTPError(RedfishError):
    """HTTP-level errors with status code."""

    def __init__(self, message, status_code=None, body=None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class Vendor(enum.Enum):
    """BMC vendor classes the toolset dispatches on."""

    SUPERMICRO = "supermicro"
    DELL = "dell"
    GENERIC = "generic"

    @classmethod
    def from_manufacturer(cls, manufacturer: str | None) -> Vendor:
        if not manufacturer:
            return cls.GENERIC
        m = manufacturer.strip().lower()
        if "supermicro" in m or m == "smci":
            return cls.SUPERMICRO
        if "dell" in m:
            return cls.DELL
        return cls.GENERIC


class RedfishClient:
    """Redfish API client for a single BMC endpoint.

    Standard library only (urllib, ssl, base64, json). Includes retry
    with exponential backoff for transient errors. Vendor-specific
    behaviour belongs in sddc.tools.{sum,idrac,racadm}; this client is
    deliberately vendor-neutral.
    """

    RETRYABLE_STATUS = {500, 502, 503, 504}
    NO_RETRY_STATUS = {400, 401, 403, 404}

    def __init__(self, host, username, password, max_retries=3, timeout=30):
        self.base_url = f"https://{host}"
        self.host = host
        self.username = username
        self.password = password
        self.max_retries = max_retries
        self.timeout = timeout
        self._auth_header = self._make_auth_header(username, password)
        self._ssl_ctx = self._make_ssl_context()
        self._vendor: Vendor | None = None

    @staticmethod
    def _make_auth_header(username, password):
        cred = f"{username}:{password}"
        encoded = base64.b64encode(cred.encode("utf-8")).decode("utf-8")
        return f"Basic {encoded}"

    @staticmethod
    def _make_ssl_context():
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _request(self, method, path, data=None, headers=None, raw=False):
        url = f"{self.base_url}{path}"
        req_headers = {"Authorization": self._auth_header}
        if headers:
            req_headers.update(headers)

        body = None
        if data is not None:
            if isinstance(data, bytes):
                body = data
            else:
                req_headers["Content-Type"] = "application/json"
                body = json.dumps(data).encode("utf-8")

        last_error = None
        for attempt in range(self.max_retries + 1):
            if attempt > 0:
                time.sleep(2**attempt)  # 2s, 4s, 8s

            try:
                req = request.Request(url, headers=req_headers, method=method, data=body)
                with request.urlopen(req, context=self._ssl_ctx, timeout=self.timeout) as resp:
                    resp_body = resp.read()
                    if raw:
                        return resp_body
                    if not resp_body:
                        return {"Success": {"Message": f"Action completed with status {resp.getcode()}."}}
                    return json.loads(resp_body.decode("utf-8"))

            except error.HTTPError as e:
                status = e.code
                try:
                    err_body = e.read().decode("utf-8")
                except Exception:
                    err_body = ""

                if status in (401, 403):
                    raise RedfishAuthError(f"Authentication failed for {self.host}: HTTP {status}")
                if status in self.NO_RETRY_STATUS:
                    raise RedfishHTTPError(
                        f"HTTP {status} from {self.host}{path}: {err_body}",
                        status_code=status,
                        body=err_body,
                    )
                if status in self.RETRYABLE_STATUS:
                    last_error = RedfishHTTPError(
                        f"HTTP {status} from {self.host}{path}",
                        status_code=status,
                        body=err_body,
                    )
                    continue
                raise RedfishHTTPError(
                    f"HTTP {status} from {self.host}{path}: {err_body}",
                    status_code=status,
                    body=err_body,
                )

            except error.URLError as e:
                last_error = RedfishConnectionError(f"Connection error to {self.host}: {e.reason}")
                continue

            except Exception as e:
                last_error = RedfishConnectionError(f"Unexpected error connecting to {self.host}: {e}")
                continue

        raise last_error

    def get(self, path):
        return self._request("GET", path)

    def post(self, path, data=None):
        return self._request("POST", path, data=data)

    def patch(self, path, data):
        return self._request("PATCH", path, data=data)

    def delete(self, path):
        return self._request("DELETE", path)

    def cgi_request(self, path, method="GET", data=None, headers=None):
        """Raw CGI request (returns bytes, e.g. for screenshots)."""
        return self._request(method, path, data=data, headers=headers, raw=True)

    def vendor(self) -> Vendor:
        """Return the BMC vendor, discovering on first call."""
        if self._vendor is None:
            self._vendor = discover_vendor(self)
        return self._vendor


def discover_vendor(client: RedfishClient) -> Vendor:
    """Probe /redfish/v1/Managers/1 and classify by Manufacturer.

    Falls back to GENERIC on any failure - vendor-specific code paths
    must check capability or vendor explicitly before invoking.
    """
    try:
        data = client.get("/redfish/v1/Managers/1")
    except RedfishError:
        return Vendor.GENERIC
    return Vendor.from_manufacturer(data.get("Manufacturer"))
