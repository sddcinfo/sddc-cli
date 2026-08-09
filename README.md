# SDDC-CLI

> **Disclaimer: unofficial and unsupported.** Provided for testing and
> evaluation only, on an "AS IS" basis, with no warranty and no support. Not
> affiliated with or endorsed by Dell. See [DISCLAIMER.md](DISCLAIMER.md).

Wiki: https://sddcinfo.github.io/sddc-cli/


Unified infrastructure management CLI for bare-metal SuperMicro E200-8D nodes running Incus OS, Linstor storage, Talos Kubernetes, and K8s application stack.

## Architecture

```
  Management Network (10.10.1.0/24, 1Gbit, eno1)
  mgmt 10.10.1.1
    |
    +-----------+-----------+-----------+-----------+
    |           |           |           |
  node1       node2       node3       node4
  10.10.1.21  10.10.1.22  10.10.1.23  10.10.1.24
  (leader)    (member)    (member)    (member)
    |           |           |           |
    +-----------+-----------+-----------+-----------+
  Storage Network (10.10.2.0/24, 10Gbit, eno3, MTU 9000)
  10.10.2.21  10.10.2.22  10.10.2.23  10.10.2.24
```

### Hardware

| | node1 | node2 | node3 | node4 |
|---|---|---|---|---|
| CPU | Xeon D-1528 6C/12T | same | same | same |
| RAM | 128GB | 64GB | 128GB | 128GB |
| SATA | sda 59GB SuperMicro SSD | same | same | same |
| NVMe | 2x 931GB Samsung 980 | same | same | same |
| BMC IP | 10.10.1.11 | 10.10.1.12 | 10.10.1.13 | 10.10.1.14 |
| OS IP | 10.10.1.21 | 10.10.1.22 | 10.10.1.23 | 10.10.1.24 |
| Storage IP | 10.10.2.21 | 10.10.2.22 | 10.10.2.23 | 10.10.2.24 |

## Installation

```bash
cd sddc-cli
pip install -e .
sddc --help
```

## CLI Structure

```
sddc
├── --node/-n/--nodes/--all (BMC node targeting)
├── --json (JSON output)
├── --verbose/-v
│
├── power status, on, off [--force], cycle, reset
├── boot get, set-next, set-persistent, ipmi-override, clear-override, bios-config
├── sensors list
├── sol connect, capture
├── console screenshot, info
├── virtual-media mount, unmount, status
├── inventory system, network, storage, memory, all
├── firmware version, product-key
├── raw redfish, ipmi, sum
├── bios get, set, compare
├── bmc get, set, compare, info
├── incusos status, add-remote, verify, download-image, generate-iso, install, provision,
│ discover-disks, verify-iso-signing, download-recovery-keys, console-log,
│ set-offline, update
├── rescue boot, set-grub-mode, wait-ssh, status, ssh, wipe-disks,
│ secureboot-status, secureboot-prepare, secureboot-cleanup,
│ dmi-set, bmc-normalize, audit
│
├── cluster init, join, setup-network, setup-bridge, setup-remote, status, verify
├── linstor install-app, prepare-storage, enable-satellites, deploy-controller, register-satellites, create-incus-pool, status, verify
├── talos setup-registry, download-image, import-image, generate-configs, create-vms, apply-configs, bootstrap, status, verify
├── k8s deploy-cni, deploy-metallb, deploy-argocd, deploy-ingress, deploy-piraeus, status, verify
└── monitoring deploy (orchestrator), deploy-stack, wait-stack-ready, mtls-pki, etcd-pki,
                   install-node-exporters, deploy-{redfish,incus,linstor,snmp,blackbox},
                   deploy-exporters-builtin, dashboards, deploy-rules,
                   reconcile-global-grafana, verify
```

> Full-stack observability is codified under `sddc monitoring`
> (HW/BMC → bare-metal → Talos/etcd → k8s → storage → network →
> ingress/mesh/PKI → DAP/NEO → synthetic SLO), `--cluster`-aware and
> idempotent. `sddc monitoring deploy --cluster <c>` re-converges the
> whole stack; `sddc monitoring verify --cluster <c>` is the
> evidence-based gate. One global Grafana lives on lab-current with a
> Prometheus datasource per cluster (mTLS ingress, trust via the age
> store). This replaced the former `sddc k8s deploy-monitoring`, which
> has been removed - `sddc monitoring` is the single canonical path.

## Phase 1: Install Incus OS

### Architecture

NVMe staging + efibootmgr BootNext install. Per-node ISOs are generated with baked-in seed config, staged onto NVMe from rescue, and booted via one-time EFI BootNext entry. After install, BootOrder is set to PXE + Disk and the staging NVMe is wiped.

PXE rescue boot uses HTTP ISO download (`url=http://.../ubuntu-rescue.iso toram`) -- NFS does not work on this firmware. Per-node GRUB mode control (`mode_nodeN=local|rescue`) ensures only the targeted node boots into rescue, with automatic fail-safe rollback. GRUB stays in rescue mode through the entire install so the node deterministically returns to rescue after the installer reboots.

### Prerequisites

- Management server (10.10.1.1) running PXE/DHCP/TFTP/HTTP services
- Base ISO downloaded: `sddc incusos download-image`
- Per-node ISOs generated: `sddc --all incusos generate-iso`
- PXE boot chain working (GRUB + rescue ISO at `/var/www/html/images/ubuntu-rescue.iso`)
- BootOrder = PXE first (managed via efibootmgr from rescue)

### Quick Deploy (single node)

```bash
sddc -n console-node1 incusos provision # Full: rescue -> wipe -> NVMe install (15 steps)
```

### Step by Step

```bash
sddc -n console-node1 rescue set-grub-mode rescue # Set rescue mode (persists)
sddc -n console-node1 power cycle # PXE -> GRUB -> rescue
sddc -n console-node1 rescue wait-ssh # Wait for rescue SSH
sddc -n console-node1 rescue wipe-disks --confirm # Wipe all disks
sddc -n console-node1 incusos install # NVMe stage -> efibootmgr -> install (9 steps)
sddc -n console-node1 incusos verify # Verify installation
```

### All 4 Nodes

```bash
sddc --all incusos generate-iso # Generate ISOs for all nodes
sddc --all incusos provision # Full workflow for all nodes
```

### Verify

```bash
sddc --all incusos status
sddc --all incusos verify
```

### Recover from "install media detected"

If a node's runtime stops with `install media detected, but the system is
already installed; please remove USB/CDROM and reboot the system`, the
NVMe staging installer left behind by `provision` is being detected by
the runtime. Run:

```bash
sddc -n console-node3 incusos clean-staging
```

This is idempotent: PXE -> rescue -> wipe NVMe -> finalize EFI BootOrder
(disk first, delete installer entry) -> grub local -> power cycle ->
wait for IncusOS API. Safe on any joiner - NVMe holds no live data
until the LINSTOR phase. Run it as a defensive cleanup after a fresh
provision flight if you've ever seen this state on these nodes before.

### Key Technical Details

**NVMe staging install**: Per-node ISOs are generated with baked-in seed config. The ISO's GPT (2048-byte sectors) is parsed with a custom Python parser (`iso_utils.parse_iso_gpt`), partitions are staged onto NVMe with 512-byte sector GPT via SSH, and a one-time EFI boot entry is created with `efibootmgr -c`. BootNext boots the installer, which installs to sda and reboots. BootOrder (PXE-only) sends the node back to GRUB rescue. From rescue, BootOrder is finalized to PXE + Disk and the NVMe staging is wiped. Redfish UefiCd does NOT work on E200-8D.

**HTTP ISO rescue (not NFS)**: NFS root hangs at "registering TCP NFSv4.1" on SuperMicro X11 firmware. Casper's `url=` parameter downloads the full ISO via HTTP into RAM. Requires `.iso` suffix in the URL.

**GRUB per-node mode control**: GRUB config has `mode_nodeN=local|rescue` variables. Default is "local" (boot from disk). `sddc rescue boot` flips the target node to "rescue", waits for SSH, then reverts to "local" via try/finally (fail-safe). `sddc rescue set-grub-mode` sets mode without auto-revert (for install flows). Ansible is the source of truth -- re-running `--tags netboot` resets all modes to "local".

**Boot order management**: PXE is always first in BootOrder (I350 management NIC, discovered via `I350.*IPv4` grep). Disk (sda) is second. IPMI boot overrides are never used. All boot order management is done via in-band `efibootmgr` from rescue SSH.

**Latest image required**: Download latest with `sddc incusos download-image` to prevent auto-updates that change TPM PCR values.

### Airgap Mode

All nodes run in fully offline mode - no internet connectivity assumed. Updates are staged from the management host.

```bash
# Provider control (durable, journal-protected against mid-flip crashes)
sddc --all incusos set-provider local --check-frequency never # primary airgap path
sddc --all incusos reconcile-provider [--recover-stale] # recover from interrupted flips
sddc --all incusos status # surfaces provider, boot_state, pending journals

# Updates - `update` flips provider local→images for the download under
# a journal-protected context manager and restores afterwards. A crash
# anywhere in the cycle leaves a recoverable record on disk.
sddc --all incusos update [--require-clean] [--force-resume]
sddc --all incusos download-recovery-keys
sddc --all incusos console-log

# Airgap install media (per-node ISO with seed config)
sddc -n console-node1 incusos generate-iso

# Optional: build a RESCUE_DATA staging tree to write to a USB stick by hand
# (IncusOS first-boot recovery mounts /dev/disk/by-partlabel/RESCUE_DATA from
# any attached medium - useful when the mgmt-host coordination path is itself
# unavailable). NOT used by `incusos provision` - the local-mirror flow above
# is what each node actually consumes.
sddc incusos mirror-apps --airgap-stage /var/www/html/airgap-stage
sddc incusos verify-airgap-stage --stage /var/www/html/airgap-stage
```

**Provider types** ([upstream docs](https://linuxcontainers.org/incus-os/docs/main/reference/system/providers/)):
- `images`: CDN at images.linuxcontainers.org
- `local`: reads from `/root/updates/` on the node - current sddc-cli airgap path
- `operations-center`: managed by FuturFusion Operations Center - the documented production-airgap path. **Reserved in `set-provider` but not yet implemented**; OC bootstrap (TLS/CA trust, token storage, discovery) is tracked as a separate phase.

**Provider-flip durability**: every flip is wrapped in a `_temp_provider` context manager that journals the prior config under `~/.config/sddc-cli/provider-journal/<node>.json` (mode 0600 in a 0700 dir, secret fields redacted). A `flock`-based per-node lock prevents concurrent operations. If anything dies mid-flip - Python crash, SIGKILL, host reboot - `sddc incusos reconcile-provider` walks the journal directory and replays restores.

**Backup-image guard (issue [#1065](https://github.com/lxc/incus-os/issues/1065))**: `update --require-clean` (default on) hard-stops before any provider flip if the node is on the backup image. Avoids the rollback-loop pattern where update attempts spin against a node that needs reinstall.

**Recovery keys**: Saved to `~/.config/sddc-cli/recovery-keys.json` (mode 0600). Contains TPM encryption recovery keys and ZFS pool recovery keys.

## Phase 2: Form Incus Cluster

### Quick Deploy

```bash
sddc cluster init # Bootstrap node1 as cluster leader
sddc cluster join # Join node2-4 (handles storage pool cleanup + stale certs)
sddc cluster setup-network # Configure eno1 (mgmt) + eno3 (storage, 10GbE MTU 9000)
sddc cluster setup-bridge # Create bridged-mgmt profile (eno1 bridge for VM networking)
sddc cluster setup-remote # Add sddc-cluster remote to local incus client
sddc cluster verify # Full cluster health check
```

### Key Technical Details

**Storage pool must be deleted before cluster join**: IncusOS auto-creates a `local` ZFS pool during first boot. If this pool exists when joining a cluster, the join fails with `Config key "source" is cluster member specific` because the preseed code tries to UPDATE the existing pool (PUT rejects node-specific keys). The `cluster join` command handles this automatically.

**Stale server certificates block repeated joins**: Failed join attempts leave server certificates in the trust store that block future joins with the same node name. The `cluster join` command detects and cleans these automatically.

**Cluster TLS certificate must include all node IPs as SANs**: The cluster certificate needs SANs for every node IP. If the cert only has localhost SANs, joining nodes cannot verify the leader's identity during the TLS handshake.

**Bridge naming -- use eno1, not incusbr0**: VMs should bridge to `eno1` (physical bridge providing direct access to 10.10.1.0/24 via DHCP) rather than `incusbr0` (NAT bridge with private 10.109.x.x subnet). IncusOS creates the `eno1` bridge automatically when the NIC has the `instances` role.

**Join operation monitoring**: The join PUT returns an async operation on the joining node. Wait for it via the `/wait` endpoint to detect failures. On success, the API restarts with cluster certs (connection lost is expected). Poll the leader's member list as confirmation.

**member_config for ZFS pools**: The join payload requires `member_config` entries with both `source` and `zfs.pool_name` set to `local/incus` (the ZFS dataset path used by IncusOS).

### Cluster Verification

```bash
$ sddc cluster verify
=== Incus Cluster Verification ===

1. Node API Connectivity: 4/4 PASS
2. Cluster Membership: 4/4 Online
3. Storage Network: 4/4 MTU=9000 routable
4. TLS Client Authentication: PASS (trusted)
5. Incus CLI Remote: PASS (sddc-cluster)

All checks passed
```

## Phase 3: Deploy Linstor Storage

### Quick Deploy

```bash
# One-time online prep (LINBIT package fetch)
sddc linstor build-controller-image # Bake Debian 13 + linstor-controller + H2 file backend → local Incus image alias

# Per-cluster (offline-friendly)
sddc linstor install-app # Install incus-linstor on all nodes (DRBD + satellite)
sddc linstor prepare-storage --yes-i-know-this-wipes # Wipe NVMe, create ZFS pools, create linstor volumes
sddc linstor enable-satellites # Enable satellite service on management network
sddc linstor deploy-controller # Launch from local image alias + attach persistent /var/lib/linstor volume
sddc linstor register-satellites # Register nodes + create LINSTOR storage pools
sddc linstor create-incus-pool # Create Incus linstor-pool (2 replicas + quorum tiebreaker)
sddc linstor verify # Full health check
```

### Key Technical Details

**IncusOS is immutable -- use native APIs**: Cannot run pvcreate/vgcreate directly on nodes. All storage management goes through the IncusOS REST API (`/os/1.0/system/storage`). NVMe drives are wiped via `incus admin os system storage wipe-drive`, ZFS pools created via PUT, and volumes via `create-volume` CLI.

**Linstor volumes must be unencrypted**: IncusOS encrypts ZFS pools by default (TPM-sealed). DRBD is incompatible with ZFS encryption, so linstor volumes are created with `"use":"linstor"` which tells IncusOS to skip encryption for that volume.

**Satellites listen on management network**: The linstor-controller runs inside a container on the NAT bridge. The storage network (10.10.2.0/24) is not routable from the container. Satellites are configured to listen on 10.10.1.x:3366 (management network) so the controller can reach them.

**Drive wipe requires expect**: The `incus admin os system storage wipe-drive` CLI has an interactive yes/no confirmation. The REST API returns 501 (not implemented). Automated wiping uses `/usr/bin/expect` to handle the prompt. The `-d` flag takes JSON: `{"id":"/dev/disk/by-id/nvme-..."}`.

**Controller is a prebuilt local Incus image**: `incus-linstor` only provides the satellite. The controller image is built once via `sddc linstor build-controller-image`, which spins up a Debian 13 container, installs `linstor-controller` + `linstor-client` from `packages.linbit.com/public trixie misc`, writes `/etc/linstor/linstor.toml` for the **H2 file backend** (LINSTOR 1.34 forward-compat - etcd backend is being removed), then publishes as local image alias `sddc/linstor-controller`. Subsequent `deploy-controller` runs launch from this local alias and **never reach `packages.linbit.com`**. This is the only command in the LINSTOR pipeline that needs internet.

**Persistent /var/lib/linstor**: `deploy-controller` mandatorily attaches a custom Incus volume (`linstor-controller-data` on the local pool) to `/var/lib/linstor`. The H2 database lives there. Container delete + relaunch with the same volume preserves the database byte-for-byte. `deploy-controller` refuses to start an existing container whose `linstor-data` device is missing - silently using the ephemeral root would lose every node/resource/storage-pool record on the next rebuild.

**ZFS thin provisioning**: LINSTOR storage pools use `zfsthin` driver against the `nvme/linstor` ZFS dataset. This enables thin provisioning and snapshots. Each node has ~1.81 TiB of NVMe storage (2x 1TB striped).

**DRBD replication**: The Incus linstor pool is configured with `place_count=2` (2 diskful replicas) plus automatic quorum tiebreaker (diskless 3rd copy). `drbd.on_no_quorum=suspend-io` prevents split-brain data corruption.

### Linstor Verification

```bash
$ sddc linstor verify
=== Linstor Verification ===

1. Controller Connectivity: PASS
2. Satellite Nodes: 4/4 ONLINE
3. Storage Pools: nvme-pool on all nodes (1.81 TiB each)
4. Resource Groups: linstor-pool (2 replicas)
5. Incus Storage Pool: linstor-pool (Created)
6. IncusOS Satellite Service: 4/4 enabled

All checks passed
```

## Phase 4: Deploy Talos Kubernetes

### Prerequisites

- Chrony NTP server on mgmt host with `allow 10.10.1.0/24` (sole time source - no public NTP fallback)
- Talos Linux image with DRBD extension downloaded from factory.talos.dev
- `docker` on mgmt host (used by `seed-mirror` to pull and save images)
- `qemu-utils` installed (for raw-to-qcow2 conversion)

### Quick Deploy

```bash
# One-time online prep (only command in this phase that hits upstream)
sddc talos seed-mirror # Pull every schematic.extensions + talos.preload_images image,
                                        # docker save → /var/www/html/incusos-mirror/talos/, write manifest.json

# Per-cluster (offline-friendly)
sddc talos download-image # Download Talos image with DRBD extension
sddc talos import-image # Convert to qcow2, create unified tarball, import to Incus
sddc talos generate-configs # Generate per-VM configs (no registry mirrors, mgmt-host NTP only)
sddc talos create-vms # Launch 7 VMs with deterministic MAC + dnsmasq dhcp-host reservation
sddc talos image-import --bundle <…> # Per-node `talosctl image import` (covers system + cri namespaces)
sddc talos apply-configs # Apply configs via configured static IP (no lease scraping)
sddc talos bootstrap # Bootstrap etcd + K8s, retrieve kubeconfig
sddc talos verify # Full health check
```

For an existing cluster, refresh node content stores in parallel:

```bash
sddc talos pre-pull --all # Parallel `talosctl image pull` against every node
sddc talos bundle --out /tmp/upgrade.tar.gz # Offline upgrade bundle from manifest.json
```

### VM Resource Allocation

| VM | Host | IP | CPU | RAM | Disk |
|----|------|----|-----|-----|------|
| k8s-control-1 | node1 | 10.10.1.31 | 4 | 8GB | 32GB |
| k8s-control-2 | node2 | 10.10.1.32 | 4 | 8GB | 32GB |
| k8s-control-3 | node3 | 10.10.1.33 | 4 | 8GB | 32GB |
| k8s-worker-1 | node1 | 10.10.1.40 | 6 | 16GB | 64GB |
| k8s-worker-2 | node2 | 10.10.1.41 | 6 | 16GB | 64GB |
| k8s-worker-3 | node3 | 10.10.1.42 | 6 | 16GB | 64GB |
| k8s-worker-4 | node4 | 10.10.1.43 | 6 | 16GB | 64GB |

Kubernetes VIP: 10.10.1.30, API port: 6443

### Key Technical Details

**Unified tarball for VM images**: Incus requires VM images as a single tarball containing `metadata.yaml` + `rootfs.img` (qcow2 format). The raw disk image from factory.talos.dev must first be converted via `qemu-img convert -f raw -O qcow2`, then packaged into a `.tar.gz` with the metadata. A split metadata.tar.xz + raw file approach imports as CONTAINER type, not VM.

**Image lifecycle is on-node content store, not registry mirror**: Talos 1.13+ exposes `talosctl image pull/list/import` against a per-node content store. We pre-stage every required image via `seed-mirror` (online), then `image-import --bundle` populates each node's content store directly. The legacy `docker registry:2` mirror + `machine.registries.mirrors` block were removed - Talos pulls from the local content store, no registry indirection.

**NTP**: Talos blocks etcd start until time sync succeeds. Chrony on the mgmt host (`allow 10.10.1.0/24`) is the **sole** time source - no public NTP fallback is configured, because an offline mgmt host has no business chasing `time.google.com`. Chrony needs ~2 minutes after install to stabilise.

**Deterministic MAC + dnsmasq reservation**: `create-vms` derives a MAC for each VM from its configured static IP (`52:54:00:<a>:<b>:<c>` from the last three IP octets), locks it on the Incus VM via `volatile.eth0.hwaddr`, and writes `/etc/dnsmasq.d/sddc-talos.conf` with `dhcp-host=<mac>,<ip>,<name>,infinite` lines so the VM lands on its configured IP from the very first DHCP lease. `apply-configs` then targets each VM's configured static IP directly - no lease-file scraping.

**Single-boot disk resize**: `create-vms` uses `incus init` (not launch) so `volatile.root.apply_quota=true` and `device set root size=...` are applied to a stopped VM before the first start. The LINSTOR driver resizes the DRBD volume on first boot - no stop/start cycle needed.

**Multi-document YAML**: `talosctl gen config` outputs YAML with `---` separators. Use `yaml.safe_load_all()` and take `docs[0]` to get the config dict.

**Empty talosconfig endpoints**: `talosctl gen config` creates a talosconfig with empty `endpoints: []`. The `generate-configs` command now injects CP IPs into the endpoints automatically.

**Config changes need reboot**: `talosctl patch mc` applies config "without reboot" but in-flight containerd pulls don't pick up new mirror config. A full node reboot is required for registry mirror changes to take effect.

**Bootstrap after reboot**: If a CP node reboots before etcd has started running, etcd returns to "waiting to join cluster" state. Re-run `talosctl bootstrap --nodes 10.10.1.31` to retry.

### Talos Verification

```bash
$ sddc talos verify
=== Kubernetes Cluster Verification ===

1. Incus VM Status:
  [PASS] k8s-control-1: Running (on node1)
  [PASS] k8s-control-2: Running (on node2)
  [PASS] k8s-control-3: Running (on node3)
  [PASS] k8s-worker-1: Running (on node1)
  [PASS] k8s-worker-2: Running (on node2)
  [PASS] k8s-worker-3: Running (on node3)
  [PASS] k8s-worker-4: Running (on node4)

2. Talos Health: PASS
3. Kubernetes API: PASS (VIP 10.10.1.30:6443)
4. Kubernetes Nodes: 7/7 (NotReady expected before CNI)
5. System Pods: All Running

All checks passed
```

## Phase 5: Deploy K8s Application Stack

### Quick Deploy

```bash
sddc k8s deploy-cni # Cilium CNI with kube-proxy replacement
sddc k8s deploy-piraeus # Piraeus Operator + Linstor CSI (default StorageClass)
sddc k8s deploy-metallb # MetalLB L2 load balancer (10.10.1.50-79)
sddc k8s deploy-ingress # NGINX Ingress Controller via ArgoCD (10.10.1.60)
sddc k8s deploy-argocd # ArgoCD GitOps with HTTP ingress
sddc k8s verify # Full application stack verification
sddc monitoring deploy # Full-stack observability (Prometheus/Grafana + all exporters)
sddc monitoring verify # Evidence-based observability gate
```

### Deployed Components

| Component | Version | Details |
|-----------|---------|---------|
| Cilium CNI | 1.17.3 | kube-proxy replacement, Hubble observability |
| MetalLB | 0.15.3 | L2 mode, FRR backend, IP pool 10.10.1.50-79 |
| ArgoCD | 3.3.0 | GitOps, HTTP insecure mode for ingress |
| NGINX Ingress | 4.11.3 | 2 replicas, default IngressClass, LB at 10.10.1.60 |
| Piraeus/Linstor CSI | v2 | External controller at 10.10.1.122, hostNetwork satellites |
| kube-prometheus-stack | 65.8.1 | Prometheus (2x 100Gi), AlertManager (2x 10Gi), Grafana (20Gi) |
| Incus Exporter | custom | Python stdlib, queries Incus REST API with TLS client cert |
| Redfish Exporter | custom | Python stdlib, queries BMC sensors + power metrics |

### Access URLs

| Service | URL | IP |
|---------|-----|----|
| Grafana | http://grafana.apps.sddc.info | 10.10.1.50 (LB) |
| AlertManager | http://alertmanager.apps.sddc.info | 10.10.1.51 (LB) |
| ArgoCD | http://argocd.apps.sddc.info | 10.10.1.60 (Ingress) |
| Prometheus | http://prometheus.apps.sddc.info | 10.10.1.60 (Ingress) |

### Key Technical Details

**Cilium kube-proxy replacement**: When `kubeProxyReplacement=true`, Cilium init containers cannot reach the K8s API via the cluster service IP (10.96.0.1) because kube-proxy is not running yet. Must set `k8sServiceHost` and `k8sServicePort` to the actual VIP (10.10.1.30:6443) so Cilium can reach the API directly during bootstrap.

**PodSecurity Admission (PSA) namespace labeling**: MetalLB speaker and Prometheus node-exporter require privileged capabilities (NET_ADMIN, SYS_ADMIN, hostNetwork, hostPID, hostPath). The `metallb-system` and `monitoring` namespaces must be labeled with `pod-security.kubernetes.io/enforce=privileged` or the DaemonSet pods will be forbidden.

**ArgoCD v3.x server-side apply**: The applicationsets CRD exceeds the 262144-byte annotation limit for client-side apply. Must use `kubectl apply --server-side --force-conflicts`. Additionally, the `public.ecr.aws/docker/library/redis` image is unreachable from Japan -- the manifest is downloaded locally and the redis image reference is replaced with Docker Hub before applying.

**Piraeus on Talos Linux**: Talos has an immutable `/etc` filesystem. The LinstorSatelliteConfiguration must: (1) delete systemd-related init containers (drbd-module-loader, drbd-shutdown-guard) and volumes, (2) redirect LVM paths from `/etc/lvm/` to `/var/etc/lvm/` using DirectoryOrCreate hostPath volumes, (3) use `hostNetwork: true` with `dnsPolicy: ClusterFirstWithHostNet` so satellites get host IPs reachable by the external controller.

**External LINSTOR controller networking**: K8s VMs only have management network connectivity (10.10.1.x). The LinstorCluster CR must point to the controller's management IP (10.10.1.122:3370, bridged eno1 NIC), not the storage network IP (10.10.2.x) which VMs cannot reach.

**Custom exporters use only Python stdlib**: Both the Incus exporter and Redfish exporter run in `python:3.14-slim` containers with scripts mounted via ConfigMap. They use only standard library modules (urllib, ssl, json, http.server) -- no pip install needed. Both implement metrics caching (30-60s TTL) and separate `/healthz` endpoints for probes (collecting metrics from 4 nodes is too slow for 1-second probe timeouts).

### K8s Verification

```bash
$ sddc k8s verify
=== Kubernetes Application Stack Verification ===

1. Kubernetes API: [PASS]
2. Node Status: 7/7 Ready
3. Cilium CNI: [PASS] Helm release exists
4. MetalLB: [PASS] Helm release exists
5. ArgoCD: [PASS] 7 pods running
6. NGINX Ingress: [PASS] 3 pods running
7. Piraeus Storage: [PASS] Linstor StorageClass exists
8. Monitoring: [PASS] 15 pods running

All checks passed
```

## PXE Boot Chain and Secure Boot

### Architecture

```
UEFI Firmware (Secure Boot enabled, Custom Mode)
  |
  |-- Firmware db contains: Microsoft UEFI CA + SDDC custom cert + IncusOS certs + Canonical cert
  |
  v
PXE DHCP (dnsmasq) --> serves "grubx64.efi" directly (no shim)
  |
  v
TFTP: grubx64.efi (custom-patched, signed with SDDC cert)
  |-- Patch 1: efidisk module NOP'd (prevents NVMe ESP hang)
  |-- Patch 2: grub_efi_get_secureboot() returns 0 (prevents lockdown + shim_lock check)
  |
  v
HTTP: grub.cfg from http://10.10.1.1/grub/grub.cfg
  |-- Per-node mode variables: mode_nodeN=local|rescue
  |-- MAC-based node identification
  |-- Default: "Boot from local disk" (exit to UEFI)
  |-- Rescue: HTTP ISO download (url=http://.../ubuntu-rescue.iso toram)
  |
  v
Local disk boot: IncusOS (systemd-boot + UKI, signed with IncusOS cert)
```

### Why Custom GRUB is Required

Two SuperMicro E200-8D firmware bugs require binary patching Ubuntu's GRUB:

1. **efidisk module hangs on NVMe ESPs**: When GRUB's `grub_efidisk_init()` scans EFI block devices, it hangs on SuperMicro X11 firmware when NVMe drives have EFI System Partitions. Manifests as a completely black screen with no output. Stock Ubuntu GRUB (grubx64.efi.stock-ubuntu) exhibits this when sda has an IncusOS ESP.

2. **GRUB lockdown blocks kernel loading without shim**: Ubuntu GRUB 2.12 has a hardcoded check: when `grub_efi_get_secureboot()` returns ENABLED (3), GRUB activates lockdown mode and registers the `shim_lock` verifier. The `linux` command then requires the `shim_lock` EFI protocol (provided by shim) to validate kernels. Without shim in the boot chain, `grub_linuxefi_secure_validate()` always fails with "shim_lock protocol not found" and "you need to load the kernel first." This happens regardless of firmware db contents.

**Why not use shim?** Shim's MokManager fallback does not work in PXE context on this firmware -- shim cannot construct a TFTP device path for mmx64.efi. Shim's PKCS#7 verification also doesn't properly handle self-signed certificates as trust anchors in the firmware db. Both cert-based and hash-based enrollment in db failed with shim.

### Custom GRUB Build Process

**Source binary**: Ubuntu GRUB 2.12-1ubuntu7.3 (`grubnetx64.efi.signed` from `grub-efi-amd64-signed` package), with efidisk module already excluded during `grub-mkimage`.

**Files in `secure-boot/` directory**:

| File | Description |
|------|-------------|
| `grubx64-unsigned.efi` | Base patched GRUB (720,896 bytes, efidisk NOP'd, no signature) |
| `grubx64-sb-patched.efi` | Both patches applied (efidisk + secureboot detection) |
| `grubx64-sb-signed.efi` | Final signed binary deployed to TFTP |
| `MOK.key` | RSA-2048 private signing key (chmod 600) |
| `MOK.crt` | PEM certificate (CN=SDDC MOK Signing Key, 10yr) |
| `MOK.der` | DER-encoded certificate for firmware enrollment |
| `MOK.esl` | EFI Signature List format for firmware db |
| `incusos-db-2026.der` | IncusOS Secure Boot 2026 R1 cert (from ISO `/keys/`) |
| `canonical-signing.der` | Canonical Ltd. Secure Boot Signing (2022 v1) cert |
| `EVERYTHING.esl` | Combined ESL (DO NOT USE for BIOS enrollment -- use individual `.cer` files) |
| `grubx64-no-efidisk-signed.efi` | Backup: signed GRUB with efidisk excluded (851KB variant) |

### Patch 1: efidisk NOP (already applied in base binary)

The `grub-mkimage` step excludes the efidisk module entirely. If starting from a stock grubnetx64.efi that includes efidisk, the `grub_efidisk_init` and `grub_efidisk_fini` functions must be patched to NOP (`xor eax,eax; ret`).

### Patch 2: grub_efi_get_secureboot Bypass

**Function location**: File offset `0x71fd` in `grubx64-unsigned.efi`
**Function behavior**: Reads EFI variables `SecureBoot`, `SetupMode`, `MokSBState` and returns:
- 0 (UNSET), 1 (UNKNOWN), 2 (DISABLED) = no lockdown
- 3 (ENABLED) = activates lockdown + shim_lock verifier

**Two callers** (at offsets 0x64d4 and 0x73d5) both check `cmp $0x3, %al`:
- Caller 1: If ENABLED, calls `grub_lockdown()` + `grub_shim_lock_verifier_setup()`
- Caller 2: If ENABLED, registers the shim_lock verifier

**Patch**: Replace function body at offset 0x7201 with `xor eax,eax; ret` (always returns 0):

| Offset | Original | Patched | Meaning |
|--------|----------|---------|---------|
| `0x7201` | `48` | `31` | REX.W prefix -> xor opcode |
| `0x7202` | `bf` | `c0` | movabs rdi -> eax,eax operand |
| `0x7203` | `ec` | `c3` | immediate byte -> ret instruction |

**Critical**: The original instruction at 0x7201 is `movabs $0xf2ec, %rdi` (10 bytes) with an 8-byte absolute address at 0x7203. The PE `.reloc` section has a DIR64 relocation entry at file offset 0xaf640 pointing to RVA 0x7203. If not neutralized, the UEFI PE loader adds the image load delta to offset 0x7203 at load time, corrupting the `c3` (ret) byte.

| Offset | Original | Patched | Meaning |
|--------|----------|---------|---------|
| `0xaf640` | `03` | `00` | Reloc entry low byte (type DIR64 -> ABSOLUTE) |
| `0xaf641` | `a2` | `00` | Reloc entry high byte (NOP entry) |

**Total: 5 bytes modified across 2 locations.**

**Resulting disassembly**:
```
71fd: f3 0f 1e fa endbr64 ; CET landing pad preserved
7201: 31 c0 xor %eax,%eax ; return 0 (UNSET)
7203: c3 ret ; immediate return
```

### How to Recreate the Patched GRUB

```bash
cd /home/sysadmin/claude/sddc-cli/secure-boot

# 1. Start from the base unsigned GRUB (efidisk already excluded)
cp grubx64-unsigned.efi grubx64-sb-patched.efi

# 2. Apply secureboot detection bypass (5 bytes)
python3 -c "
data = bytearray(open('grubx64-sb-patched.efi', 'rb').read())
# Patch function: endbr64; xor eax,eax; ret
data[0x7201] = 0x31 # xor opcode
data[0x7202] = 0xc0 # eax,eax
data[0x7203] = 0xc3 # ret
# Neutralize relocation entry for patched address
data[0xaf640] = 0x00
data[0xaf641] = 0x00
open('grubx64-sb-patched.efi', 'wb').write(data)
"

# 3. Verify disassembly (should show: endbr64; xor eax,eax; ret)
objdump -d --start-address=0x71fd --stop-address=0x7210 grubx64-sb-patched.efi

# 4. Sign with SDDC custom key
sbsign --key MOK.key --cert MOK.crt --output grubx64-sb-signed.efi grubx64-sb-patched.efi

# 5. Verify signature
sbverify --cert MOK.crt grubx64-sb-signed.efi

# 6. Deploy to TFTP
sudo cp grubx64-sb-signed.efi /var/lib/tftpboot/grubx64.efi
```

### How to Generate the Signing Key (one-time)

```bash
cd /home/sysadmin/claude/sddc-cli/secure-boot

# Generate RSA-2048 key pair (10-year validity)
openssl req -new -x509 -newkey rsa:2048 -sha256 -days 3650 \
    -nodes -subj "/CN=SDDC MOK Signing Key" \
    -keyout MOK.key -out MOK.crt
chmod 600 MOK.key

# Convert to DER format for firmware enrollment
openssl x509 -in MOK.crt -outform DER -out MOK.der
```

### Firmware db Enrollment (per node, one-time via BIOS)

The firmware db (Authorized Signatures) must contain certificates for ALL EFI binaries in the boot chain:

| Certificate | Purpose | File |
|-------------|---------|------|
| SDDC Custom Secure Boot Signing Key | Verifies our patched GRUB during PXE boot | `MOK.der` |
| Incus OS - Secure Boot 2026 R1 | Verifies IncusOS systemd-boot + UKI | `incusos-db-2026.der` |
| Canonical Ltd. Secure Boot Signing (2022 v1) | Verifies rescue kernel (vmlinuz) | `canonical-signing.der` |
| Microsoft Windows Production PCA 2011 | Default, already in firmware | (pre-installed) |
| Microsoft UEFI CA 2011 | Default, already in firmware | (pre-installed) |

**Enrollment procedure** (SuperMicro E200-8D BIOS):

1. Stage cert files: `sddc --all rescue secureboot-prepare --confirm` (creates FAT32 on NVMe with 3 `.cer` files)
2. Boot into BIOS: `sddc --all boot set-next BiosSetup && sddc --all power cycle`
3. Security -> Secure Boot -> Key Management -> Authorized Signatures (db)
4. For EACH of the 3 `.cer` files on the NVMe partition:
   - Select **Append** (NOT Replace -- preserves factory Microsoft/SuperMicro certs)
   - Browse to the NVMe disk -> select `.cer` file
   - Format: **Public Key Certificate** (NOT Authenticated Variable)
   - Confirm enrollment
5. Enable Secure Boot: Security -> Secure Boot -> set to **Enabled**
6. Save & Exit (F4)
7. After boot: `sddc --all rescue secureboot-cleanup --confirm` (removes staging partition)

**Important**: Do NOT use `EVERYTHING.esl` -- the BIOS UI cannot parse multi-cert ESL files correctly. Enroll each `.cer` file individually using "Public Key Certificate" format.

**Note**: The E200-8D has NO Redfish SecureBoot API. All key management is manual via BIOS console.

### Embedded GRUB Config

The custom GRUB has an embedded config (built with `grub-mkimage --config=grub-embed-http.cfg`):

```
set feature_net_search_cfg=n
set net_default_server=10.10.1.1
echo "Custom netboot GRUB loading config via HTTP..."
configfile (http,10.10.1.1)/grub/grub.cfg
```

This prevents GRUB from searching local disks for config files (which would fail with efidisk NOP'd) and instead loads the GRUB config via HTTP from the management server.

**Source files**: `/home/sysadmin/claude/ansible-provisioning-server/files/custom-grub/`

### GRUB Config Deployment

Two identical GRUB configs are deployed by Ansible:
- **TFTP**: `/var/lib/tftpboot/grub.cfg` (stock GRUB reads this)
- **HTTP**: `/var/www/html/grub/grub.cfg` (custom GRUB reads this via embedded config)

**Template**: `ansible-provisioning-server/roles/netboot/templates/grub.cfg.j2`
**Deploy**: `ansible-playbook -i inventory site.yml --tags netboot`

Runtime mode flips use `sudo tee` to both files (files owned by dnsmasq/www-data). Ansible re-run resets all modes to "local."

### Security Model

With this configuration, the Secure Boot protection chain is:

1. **Firmware verifies GRUB**: Checks Authenticode signature against db (our cert is enrolled) -- PROTECTED
2. **GRUB loads kernel**: Our patch disables GRUB's internal shim_lock verification. The kernel is loaded directly into memory without firmware or shim validation. This is equivalent to `grub-mkimage --disable-shim-lock`.
3. **Firmware verifies IncusOS**: After install, IncusOS boots via systemd-boot + UKI, both signed with IncusOS's cert (enrolled in db) -- PROTECTED

**Threat model**: Only EFI binaries signed with keys enrolled in the firmware db can be loaded as first-stage bootloaders. GRUB is trusted to load kernels without additional verification. This is the standard approach for self-managed UEFI Secure Boot deployments that don't rely on Microsoft's UEFI CA chain.

### DHCP Boot Configuration

**File**: `/etc/dnsmasq.d/provisioning.conf`

```
# EFI firmware: serve grubx64.efi directly (no shim -- cert in firmware db)
dhcp-boot=tag:efi-x86_64,tag:!ipxe,grubx64.efi
dhcp-boot=tag:ipxe,autoexec.ipxe
```

**Important**: DHCP serves `grubx64.efi` directly, NOT `shimx64.efi`. Shim is NOT used because:
- Shim's MokManager fallback doesn't work in PXE context on this firmware
- Shim's PKCS#7 verification doesn't handle self-signed certs in db properly
- Firmware's direct verification via db works correctly with our enrolled cert

### Secure Boot Operational Runbook

Complete procedure to enable Secure Boot on all nodes from a clean baseline (all nodes in rescue, disks wiped).

**Prerequisites**: Nodes in rescue mode, disks wiped, Secure Boot disabled, factory keys present (PK=1, KEK=1, db=4, dbx=77).

```bash
# 1. Verify baseline (all nodes should be identical)
sddc --all rescue secureboot-status
sddc --all rescue audit

# 2. Normalize BMC config and DMI (optional, fixes inconsistencies)
sddc --all rescue bmc-normalize
sddc --all rescue dmi-set --product "SYS-E200-8D"

# 3. Stage Secure Boot certificates on NVMe FAT32 partitions
sddc --all rescue secureboot-prepare --confirm

# 4. Boot into BIOS for manual enrollment
sddc --all boot set-next BiosSetup
sddc --all power cycle

# 5. MANUAL: In each node's BIOS console:
# a. Security -> Secure Boot -> Key Management -> Authorized Signatures (db)
# b. Append -> NVMe disk -> MOK.cer (Public Key Certificate format)
# c. Append -> NVMe disk -> INCUS26.cer (Public Key Certificate format)
# d. Append -> NVMe disk -> CANON.cer (Public Key Certificate format)
# e. Security -> Secure Boot -> set to Enabled
# f. Save & Exit (F4)

# 6. Wait for nodes to PXE boot into rescue
sddc --all rescue wait-ssh --timeout 360

# 7. Verify Secure Boot is enabled with correct certs
sddc --all rescue secureboot-status
# Expected: Secure Boot: ENABLED, db: 7 cert(s) (4 factory + 3 custom)

# 8. Clean up NVMe staging partitions
sddc --all rescue secureboot-cleanup --confirm

# 9. Final audit
sddc --all rescue audit
```

**Troubleshooting**:
- "Invalid Signature Detected": GRUB binary on TFTP is not signed. Deploy `secure-boot/grubx64-sb-signed.efi` to `/var/lib/tftpboot/grubx64.efi`.
- "shim_lock protocol not found" / "you need to load the kernel first": GRUB is missing the secureboot bypass patch, or shim is in the chain (should NOT be). Verify dnsmasq serves `grubx64.efi` directly, not `shimx64.efi`.
- "Security Violation" from shim: Shim does not work with self-signed certs on this firmware. Remove shim from boot chain.
- db shows 4 instead of 8 certs: Factory keys were wiped. Use BIOS "Restore Factory Keys" before enrolling custom certs.

### TFTP Files

| File | Size | Description |
|------|------|-------------|
| `grubx64.efi` | 723,280 bytes | Active: signed patched GRUB (deployed to production) |
| `grubx64.efi.stock-ubuntu` | 2,344,840 bytes | Backup: stock Canonical-signed GRUB (DO NOT USE -- has efidisk + shim_lock issues) |
| `shimx64.efi` | 966,664 bytes | Microsoft-signed shim (NOT USED -- kept for reference) |
| `mmx64.efi` | 856,280 bytes | MokManager (NOT USED -- doesn't work in PXE context) |

## Deployment Phases

| Phase | Status | Description |
|-------|--------|-------------|
| 1. Install Incus OS | Complete | All 4 nodes running IncusOS |
| 2. Form Incus Cluster | Complete | 4-node cluster, storage network, bridged profile |
| 3. Deploy Linstor Storage | Complete | DRBD replicated NVMe storage, ~7.24 TiB total |
| 4. Deploy Talos Kubernetes | Complete | 3 CP + 4 worker VMs, etcd healthy, K8s API up |
| 5. Deploy K8s App Stack | Complete | Cilium, MetalLB, ArgoCD, NGINX Ingress, Piraeus/Linstor CSI, Monitoring |
| 6. Secure Boot + PXE Boot | Complete | Custom GRUB signed with MOK, 4 certs enrolled in firmware db, all 4 nodes verified |
| 7. Airgap Mode | Complete | RESCUE_DATA install ISO + provider=local + durable provider-flip journal + LINSTOR controller prebuilt image + Talos image-import (no registry mirror) |
