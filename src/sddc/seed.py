"""IncusOS seed tar generation for per-node ISO provisioning."""

import io
import os
import tarfile

# Byte offset where IncusOS expects the seed tar in the ISO
SEED_OFFSET = 2148532224


def build_seed_tar(node, client_cert_path=None, provider_url=None, is_cluster_leader=True):
    """Build a seed tar archive for a node.

    Args:
        node: Node dataclass instance
        client_cert_path: path to Incus client cert (default: ~/.config/incus/client.crt).
            Required for both leader and joiner - both preseed the
            mgmt-admin client cert so ``sddc cluster join`` can call
            PUT /1.0/cluster on the joiner with trusted-client auth.
        provider_url: HTTP base URL of the local IncusOS mirror, e.g.
            ``http://10.10.1.1/incusos-mirror/os``. When set, the seed
            includes ``provider.yaml`` pointing the ``images`` provider
            at this URL so first-boot fetches apps from the local mirror
            over plain HTTP - no DNS redirect / TLS / CA injection.
        is_cluster_leader: Controls only the apply_defaults flag in
            incus.yaml - True creates the local ZFS pool + incusbr0
            bridge, False does not (so cluster-join can distribute them
            without conflicting). Both sides still preseed the trust
            cert. Per upstream incus-os api/seed/incus.go, ApplyDefaults
            and Preseed are independent fields. Per upstream IncusOS
            tutorial doc/tutorials/incus-cluster.md, joining servers
            cannot have preexisting networks or storage pools defined.

    Returns:
        bytes: tar archive content

    Note: an earlier revision wrote ``security.yaml`` with custom_ca_certs
    intending to inject a local-mirror CA at install time. That seed
    file was never processed by incus-osd (no seed/security.go in
    upstream - see internal/seed/{applications,incus,install,network,
    provider,update}.go). The cert never hit the trust store and the
    install fell back to the public CDN. The replacement is provider.yaml
    above: bypass TLS entirely by pointing at HTTP-served local mirror.
    """
    if client_cert_path is None:
        client_cert_path = os.path.expanduser("~/.config/incus/client.crt")

    with open(client_cert_path) as f:
        cert_content = f.read()

    install_yaml = _build_install_yaml(node)
    applications_yaml = _build_applications_yaml()
    incus_yaml = _build_incus_yaml(node, cert_content, is_cluster_leader)
    network_yaml = _build_network_yaml(node)
    update_yaml = _build_update_yaml()

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        _add_file(tar, "install.yaml", install_yaml)
        _add_file(tar, "applications.yaml", applications_yaml)
        _add_file(tar, "incus.yaml", incus_yaml)
        _add_file(tar, "network.yaml", network_yaml)
        _add_file(tar, "update.yaml", update_yaml)
        if provider_url:
            _add_file(tar, "provider.yaml", _build_provider_yaml_images(provider_url))

    return buf.getvalue()


def inject_seed(base_image, seed_data, output_dir, node):
    """Copy base ISO and inject seed tar at the expected offset.

    Args:
        base_image: path to base IncusOS ISO
        seed_data: bytes of the seed tar
        output_dir: directory for output ISO
        node: Node dataclass instance

    Returns:
        str: path to generated ISO
    """
    output_path = os.path.join(output_dir, f"incus-os-{node.os_hostname}.iso")

    with open(base_image, "rb") as src, open(output_path, "wb") as dst:
        while True:
            chunk = src.read(8 * 1024 * 1024)
            if not chunk:
                break
            dst.write(chunk)

    with open(output_path, "r+b") as f:
        f.seek(SEED_OFFSET)
        f.write(seed_data)

    return output_path


def _add_file(tar, name, content):
    """Add a text file to a tar archive."""
    data = content.encode("utf-8")
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


def _build_install_yaml(node):
    """Build install.yaml with target disk.

    Defensively layered so the installer can never pick one of the
    1 TiB Samsung NVMe drives (reserved for LINSTOR data) over the
    ~60 GiB SATA boot SSD:

      max_size:   "100GiB"   ── eliminates 1 TiB NVMe candidates
      min_size:   "20GiB"    ── eliminates anything tiny / nonsense
      sort_order: "smallest" ── deterministic tiebreaker (sda wins)

    Why no id selector: empirically the IncusOS install env's lsblk
    reports `id-link` for SATA drives as the WWN form
    (e.g. "wwn-0x515d92517c000278") rather than the ata-model form
    (e.g. "ata-SuperMicro_SSD_<serial>") that nodes.json carries. A
    substring match against "ata-..." then misses, the readlink
    fallback in incus-os internal/install/install.go:609 needs the
    seed's id literal to be present in /dev/disk/by-id, and even when
    the symlink exists the resolution can fail silently in the
    install-env udev state. Empirically: 5+ rounds with id-based
    targeting on node4 all landed on an NVMe. Size+sort filters key
    on device.Size which IS reliably populated by lsblk -b, so they
    always work.

    See incus-os internal/install/install.go: getAllTargets pre-filter
    at line ~509 + getTargetDevice size/sort logic at ~622-655.
    """
    return (
        "force_install: true\n"
        "force_reboot: true\n"
        "target:\n"
        '  max_size: "100GiB"\n'
        '  min_size: "20GiB"\n'
        '  sort_order: "smallest"\n'
    )


def _build_applications_yaml():
    """Build applications.yaml with incus and incus-linstor."""
    return 'applications:\n  - name: "incus"\n  - name: "incus-linstor"\n'


def _build_incus_yaml(node, cert_content, is_cluster_leader):
    """Build incus.yaml.

    Per upstream incus-os api/seed/incus.go: ``ApplyDefaults`` and
    ``Preseed`` are INDEPENDENT fields. Setting ``apply_defaults: false``
    only disables the auto-creation of the ``local`` ZFS storage-pool
    Incus definition and the ``incusbr0`` bridge - the ``preseed`` block
    is still applied verbatim. So joiners can (and must) carry a
    ``preseed`` that sets ``core.https_address`` and trusts the
    mgmt-admin client cert, while still skipping the default pool/bridge
    that conflicts with cluster-join.

    Leader (apply_defaults=true): default ``local`` pool + incusbr0 +
    preseed mgmt-admin cert + core.https_address.

    Joiner (apply_defaults=false): NO default pool/bridge (cluster join
    distributes them) BUT preseed still adds mgmt-admin trust + listen
    address. Without this, the cluster-join PUT /1.0/cluster on the
    joiner returns 403 ('not authorized') - the join endpoint requires
    a trusted client cert in current Incus, the cluster_token alone is
    not enough.

    Per upstream IncusOS tutorial doc/tutorials/incus-cluster.md the
    joining-server image must NOT have ``Apply default configuration``
    enabled - that's the apply_defaults=false flag. The tutorial's CLI
    recipe (``incus cluster join my-cluster: server2:``) presupposes
    operator-CLI trust on both remotes; we wire that trust via the seed
    instead so ``sddc cluster join`` can drive the API directly.
    """
    cert_lines = cert_content.strip().split("\n")
    cert_block = "\n".join("        " + line for line in cert_lines)
    apply_defaults = "true" if is_cluster_leader else "false"
    return (
        f"apply_defaults: {apply_defaults}\n"
        "preseed:\n"
        "  config:\n"
        f'    core.https_address: "{node.os_ip}:8443"\n'
        "  certificates:\n"
        '    - name: "mgmt-admin"\n'
        '      type: "client"\n'
        "      certificate: |\n"
        f"{cert_block}\n"
    )


def _build_update_yaml():
    """Build update.yaml - disable auto-update polling, pin the channel.

    The default channel is "stable" but as of 2026-04 IncusOS publishes
    new versions to the "testing" channel only (per the public index.sjson
    metadata: every 2026-04 update has channels=["testing"]). Booting
    against a stable-only mirror lookup logs:

      WARN The configured update channel doesn't currently hold any image
      channel=stable

    and the SecureBoot/cert update fetch returns no candidates. Pinning
    to "testing" matches what the mirror actually carries, so first-boot
    finds the right metadata.
    """
    return 'check_frequency: "never"\nchannel: "testing"\n'


def _build_provider_yaml_images(server_url):
    """Build provider.yaml pointing the `images` provider at a local mirror.

    incus-osd (lxc/incus-os internal/providers/provider_images.go) honours
    a ``config.server_url`` override on the images provider. Setting it
    to an HTTP URL on the mgmt host bypasses both DNS redirection and
    TLS - first-boot fetches from a plain-HTTP local mirror.

    A second config field - ``update_ca`` - is mandatory whenever
    ``server_url`` is overridden. provider_images.go:load() only loads
    the embedded IncusOS root CA when ``server_url`` is empty (line 232,
    `if p.serverURL == ""` branch). With our override, ``p.updateCA``
    stays empty, ``VerifySMIME(ctx, "", index.sjson)`` fails, and the
    images provider silently does not fetch any apps - the user-visible
    symptom is "OS booted, no Incus daemon, port 8443 refused". We
    inline the upstream root cert (vendored from
    lxc/incus-os/incus-osd/certs/files/root-E1.crt at
    src/sddc/data/incusos/upstream-update-ca.crt) so sjson signature
    verification works against our locally-mirrored upstream-signed
    metadata.

    Args:
        server_url: e.g. ``http://10.10.1.1/incusos-mirror/os`` (the
            ``/os`` suffix matches the upstream layout - IncusOS appends
            ``/index.sjson`` and ``/<version>/<filename>`` to it).
    """
    ca_path = os.path.join(os.path.dirname(__file__), "data", "incusos", "upstream-update-ca.crt")
    with open(ca_path) as f:
        ca_pem = f.read().strip()
    # YAML block scalar - keep the cert body on indented lines under the
    # update_ca key so the strict yaml loader reads it as a single string.
    indent = "    "
    ca_block = "\n".join(indent + line for line in ca_pem.split("\n"))
    return f'name: "images"\nconfig:\n  server_url: "{server_url}"\n  update_ca: |\n{ca_block}\n'


def _build_network_yaml(node):
    """Build network.yaml with per-node static IP configuration.

    Uses hwaddr matching (proven working format from previous deployments).
    """
    storage_mac = node.storage_mac
    if not storage_mac:
        raise ValueError(f"Node {node.os_hostname} has no storage_mac set in nodes.json.")

    lines = [
        "dns:",
        "  nameservers:",
        '    - "10.10.1.1"',
        "interfaces:",
        '  - name: "mgmt"',
        f'    hwaddr: "{node.os_mac}"',
        "    addresses:",
        f'      - "{node.os_ip}/24"',
        "    routes:",
        '      - to: "0.0.0.0/0"',
        '        via: "10.10.1.1"',
        '  - name: "storage"',
        f'    hwaddr: "{storage_mac}"',
        "    addresses:",
        f'      - "{node.storage_ip}/24"',
        "    mtu: 9000",
    ]
    return "\n".join(lines) + "\n"
