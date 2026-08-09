"""Cluster-level primitives - TLS cert generation and cluster API helpers.

Stable tool-layer surface for sddc.commands.cluster and (later) blueprint
plugins under sddc.blueprint.plugins.os_incus.
"""

import os
import subprocess
import tempfile

from sddc.output import SddcError


def generate_cluster_cert_with_sans(nodes) -> tuple[str, str]:
    """Generate an ECDSA P-384 self-signed cert covering every node IP+hostname.

    IncusOS's auto-generated server cert has SANs = {127.0.0.1, ::1,
    <machine-id>} only. With clustering, joining nodes verify the
    leader's cert against its `core.https_address` IP, which is NOT in
    the cert - TLS verification fails. The fix is to replace the cert
    with one whose SANs include every cluster member's IP and hostname,
    then PUT it via PUT /1.0/cluster/certificate (Incus hot-reloads it).

    Args:
        nodes: iterable of objects with `.os_hostname` and `.os_ip` attrs.

    Returns:
        (cert_pem, key_pem) - PEM strings.

    Raises:
        SddcError if openssl is missing or any step fails.
    """
    # OpenSSL's @alt section uses sequential DNS.N / IP.N keys - gaps
    # in the numbering cause it to silently drop later entries. Build
    # the lists *first*, then number them sequentially.
    dns_entries = [n.os_hostname for n in nodes if n.os_hostname]
    dns_entries.append("localhost")
    ip_entries = [n.os_ip for n in nodes if n.os_ip]
    ip_entries.append("127.0.0.1")
    ip_entries.append("::1")

    san_lines = ["[req]", "distinguished_name = dn", "req_extensions = v3_req", "prompt = no", ""]
    san_lines += ["[dn]", "CN = sddc-cluster", ""]
    san_lines += [
        "[v3_req]",
        "basicConstraints = critical, CA:false",
        "keyUsage = critical, digitalSignature, keyEncipherment",
        "extendedKeyUsage = serverAuth, clientAuth",
        "subjectAltName = @alt",
        "",
        "[alt]",
    ]
    for i, host in enumerate(dns_entries, start=1):
        san_lines.append(f"DNS.{i} = {host}")
    for i, ip in enumerate(ip_entries, start=1):
        san_lines.append(f"IP.{i} = {ip}")

    workdir = tempfile.mkdtemp(prefix="sddc-cluster-cert-")
    try:
        cnf = os.path.join(workdir, "san.cnf")
        key = os.path.join(workdir, "cluster.key")
        csr = os.path.join(workdir, "cluster.csr")
        crt = os.path.join(workdir, "cluster.crt")
        with open(cnf, "w") as f:
            f.write("\n".join(san_lines) + "\n")

        steps = [
            ["openssl", "ecparam", "-name", "secp384r1", "-genkey", "-noout", "-out", key],
            ["openssl", "req", "-new", "-key", key, "-out", csr, "-config", cnf],
            [
                "openssl",
                "x509",
                "-req",
                "-in",
                csr,
                "-signkey",
                key,
                "-days",
                "3650",
                "-extensions",
                "v3_req",
                "-extfile",
                cnf,
                "-out",
                crt,
            ],
        ]
        for cmd in steps:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if r.returncode != 0:
                raise SddcError(f"openssl {cmd[1]} failed: {r.stderr.strip() or r.stdout.strip()}")

        with open(crt) as f:
            cert_pem = f.read()
        with open(key) as f:
            key_pem = f.read()
        return cert_pem, key_pem
    finally:
        # Best-effort cleanup; secrets stay only on the mgmt host's tmpfs.
        for fn in os.listdir(workdir):
            try:
                os.remove(os.path.join(workdir, fn))
            except OSError:
                pass
        os.rmdir(workdir)
