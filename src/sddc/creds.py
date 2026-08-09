"""Credential management using age encryption.

Manages .credentials.env.age in the repo root, encrypted with the
age key at ~/.config/sddcinfo/age-key.txt and recipients from .age-recipients.
"""

import os
import subprocess
import tempfile
from pathlib import Path

AGE_KEY = Path.home() / ".config" / "sddcinfo" / "age-key.txt"

# fields: env var name, prompt label, hidden input
# GH_TOKEN is the sddcinfo identity used by .envrc; PERSONAL_GH_TOKEN is a
# separately-stored personal PAT - never auto-loaded into the environment,
# read explicitly when an op needs to cross identity boundaries (e.g.,
# pushing to a personal fork like claude-code-recipes).
CREDENTIAL_KEYS = [
    ("GH_TOKEN", "GitHub PAT (sddcinfo)", True),
    ("PERSONAL_GH_TOKEN", "GitHub PAT (personal, optional)", True),
    ("CLOUDFLARE_EMAIL", "Cloudflare email", False),
    ("CLOUDFLARE_API_KEY", "Cloudflare Global API Key", True),
    ("CLOUDFLARE_ACCOUNT_ID", "Cloudflare Account ID", False),
    # Scoped Zero Trust token (preferred over the Global API Key for tunnel /
    # Access / remote-support provisioning). Minted via `sddc cloudflare token
    # mint-support`; admin box only. Optional, blank until minted.
    ("CLOUDFLARE_API_TOKEN", "Cloudflare scoped API token (Zero Trust)", True),
    # Remote-support CONNECT service token (CF-Access-Client-Id/Secret). The
    # admin box presents this to `cloudflared access ssh` to authenticate to a
    # box's self-hosted Access app (headless, no human login). Admin box only.
    ("CF_ACCESS_CLIENT_ID", "Remote-support connect service-token client id", True),
    ("CF_ACCESS_CLIENT_SECRET", "Remote-support connect service-token client secret", True),
    # The admin device's SSH PUBLIC key. Published by `sddc remote admin init` so
    # any box can self-enroll (authorize this admin) during its own bootstrap.
    # Public key, but kept in the age store so it travels with the other creds.
    ("SDDC_REMOTE_ADMIN_PUBKEY", "Remote-support admin SSH public key", False),
    ("REDFISH_USERNAME", "BMC/Redfish username", False),
    ("REDFISH_PASSWORD", "BMC/Redfish password", True),
    ("MIKROTIK_PASSWORD", "MikroTik password", True),
    ("HF_TOKEN", "Hugging Face token", True),
    # Dell Automation Platform on-prem deploy (sddc dapo / NEO).
    ("DAP_REGISTRY_PASSWORD", "DAP bootstrap registry password", True),
    ("DAPO_ADMIN_PASSWORD", "DAP orchestrator admin password", True),
    ("DAPO_BOOTSTRAP_CLIENT_ID", "DAP orchestrator bootstrap OIDC client id", False),
    ("DAPO_BOOTSTRAP_CLIENT_SECRET", "DAP orchestrator bootstrap OIDC client secret", True),
    ("DAPO_BMC_PASSWORD", "Supermicro BMC password (user 'admin', console-node*)", True),
    # community-OKD compact cluster (sddc okd).
    ("OKD_SSH_PUBKEY", "SSH public key injected into OKD-SCOS nodes", False),
    ("OKD_PULL_SECRET", "OKD pull secret JSON (blank = community fake secret)", True),
    ("OKD_RGW_ACCESS_KEY", "Rook-Ceph RGW S3 access key", False),
    ("OKD_RGW_SECRET_KEY", "Rook-Ceph RGW S3 secret key", True),
    # Full-stack observability (sddc monitoring).
    ("GRAFANA_ADMIN_PASSWORD", "Grafana admin password", True),
    ("MIKROTIK_SNMP_V3_USER", "MikroTik SNMPv3 username", False),
    ("MIKROTIK_SNMP_V3_AUTH", "MikroTik SNMPv3 SHA auth passphrase", True),
    ("MIKROTIK_SNMP_V3_PRIV", "MikroTik SNMPv3 AES priv passphrase", True),
    ("MIKROTIK_SNMP_COMMUNITY", "MikroTik SNMPv2c fallback community", True),
    ("ALERTMANAGER_WEBHOOK_URL", "Alertmanager receiver webhook URL (blank = null receiver)", True),
    ("OBS_MTLS_CA", "Cross-cluster observability mTLS CA cert (PEM)", True),
    ("OBS_MTLS_SERVER_CRT", "Observability mTLS ingress server cert (PEM)", True),
    ("OBS_MTLS_SERVER_KEY", "Observability mTLS ingress server key (PEM)", True),
    ("OBS_MTLS_CLIENT_CRT", "Observability mTLS Grafana client cert (PEM)", True),
    ("OBS_MTLS_CLIENT_KEY", "Observability mTLS Grafana client key (PEM)", True),
    # Vultr, for the Japanese egress node (sddc vultr / sddc egress). Account
    # to key mapping lives in provisioning/vultr/accounts.yaml.
    ("VULTR_API_KEY", "Vultr API key (egress account)", True),
    # The operator's public address. It is the break-glass SSH allow AND a WARP
    # split-tunnel exclude, and the two must agree: getting it wrong is how a
    # full-tunnel box locks itself out of its own management plane.
    ("SDDC_MANAGEMENT_IP", "Operator public IP for egress-node break-glass", False),
    # Access service tokens for the egress node. Two pairs, because the relay
    # and the health endpoint are separate applications gated separately: the
    # relay pair is what the calling Worker holds, the monitor pair is what
    # `sddc egress status` uses. Minted by `sddc egress rotate-token`.
    ("EGRESS_PROXY_ACCESS_ID", "Egress relay Access service-token client id", True),
    ("EGRESS_PROXY_ACCESS_SECRET", "Egress relay Access service-token client secret", True),
    ("EGRESS_MONITOR_ACCESS_ID", "Egress health Access service-token client id", True),
    ("EGRESS_MONITOR_ACCESS_SECRET", "Egress health Access service-token client secret", True),
    # The relay's own x-relay-token, behind Access. Minted per rebuild by
    # `sddc egress up` and held here so the calling Worker can be given it.
    ("EGRESS_PROXY_TOKEN", "Egress relay shared token (x-relay-token)", True),
]


class CredsError(Exception):
    """Credential management error."""

    pass


def state_root(start: Path | None = None) -> Path:
    """Resolve the SDDC state repo (CONFIG + secrets): ``SDDC_STATE_DIR`` env,
    else walk up for ``.age-recipients``."""
    env = os.environ.get("SDDC_STATE_DIR")
    if env:
        return Path(env)
    current = (start or Path(__file__)).resolve()
    if current.is_file():
        current = current.parent
    while current != current.parent:
        if (current / ".age-recipients").exists():
            return current
        current = current.parent
    raise CredsError(
        "Could not locate the SDDC state repo - set SDDC_STATE_DIR or run inside a checkout containing .age-recipients."
    )


find_repo_root = state_root  # back-compat alias


def decrypt_credentials(repo_root: Path) -> dict:
    """Decrypt .credentials.env.age and return a dict of KEY=VALUE pairs."""
    age_file = repo_root / ".credentials.env.age"
    if not age_file.exists():
        return {}

    if not AGE_KEY.exists():
        raise CredsError(
            f"Age key not found at {AGE_KEY}. Generate one with: age-keygen -o ~/.config/sddcinfo/age-key.txt"
        )

    try:
        result = subprocess.run(
            ["age", "--decrypt", "--identity", str(AGE_KEY), str(age_file)],
            capture_output=True,
            text=True,
            check=True,
        )
    except FileNotFoundError:
        raise CredsError("'age' binary not found. Install with: brew install age")
    except subprocess.CalledProcessError as e:
        raise CredsError(f"Failed to decrypt credentials: {e.stderr.strip()}")

    creds = {}
    for line in result.stdout.strip().split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            key, value = line.split("=", 1)
            creds[key.strip()] = value.strip()
    return creds


def encrypt_credentials(repo_root: Path, creds: dict):
    """Encrypt dict of KEY=VALUE pairs to .credentials.env.age."""
    recipients_file = repo_root / ".age-recipients"
    if not recipients_file.exists():
        raise CredsError(f"Recipients file not found: {recipients_file}")

    age_file = repo_root / ".credentials.env.age"

    lines = []
    for key, value in sorted(creds.items()):
        lines.append(f"{key}={value}")
    plaintext = "\n".join(lines) + "\n"

    with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as tmp:
        tmp.write(plaintext)
        tmp_path = tmp.name

    try:
        subprocess.run(
            [
                "age",
                "--encrypt",
                "--recipients-file",
                str(recipients_file),
                "--output",
                str(age_file),
                tmp_path,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
    except FileNotFoundError:
        raise CredsError("'age' binary not found. Install with: brew install age")
    except subprocess.CalledProcessError as e:
        raise CredsError(f"Failed to encrypt credentials: {e.stderr.strip()}")
    finally:
        os.unlink(tmp_path)


def load_credentials_to_env(repo_root: Path | None = None):
    """Decrypt credentials and load them into os.environ.

    Skips any keys already set in the environment (explicit env vars take precedence).
    """
    if repo_root is None:
        try:
            repo_root = find_repo_root()
        except CredsError:
            return

    try:
        creds = decrypt_credentials(repo_root)
    except CredsError:
        return

    for key, value in creds.items():
        if key not in os.environ:
            os.environ[key] = value


def set_credentials(updates: dict[str, str], repo_root: Path | None = None) -> None:
    """Merge ``updates`` into the age store (decrypt → merge → re-encrypt).

    Idempotent in the sense that re-writing identical values is a no-op
    for callers; used by ``sddc monitoring mtls-pki`` to persist the
    generated CA/keypairs into the repo's encrypted credential channel
    so trust material survives a cluster wipe. Never writes plaintext to
    the repo tree (encrypt_credentials uses a temp file it then unlinks).
    """
    if not updates:
        return
    if repo_root is None:
        repo_root = find_repo_root()
    creds = decrypt_credentials(repo_root)
    creds.update(updates)
    encrypt_credentials(repo_root, creds)


def get_credential(key: str, repo_root: Path | None = None) -> str | None:
    """Get a single credential from env vars or the age store.

    Priority: os.environ > age store > None.
    Resolves repo_root from this module's location when not provided,
    avoiding cwd dependency.
    """
    val = os.environ.get(key)
    if val:
        return val
    if repo_root is None:
        try:
            repo_root = find_repo_root()
        except CredsError:
            return None
    try:
        return decrypt_credentials(repo_root).get(key)
    except CredsError:
        return None
