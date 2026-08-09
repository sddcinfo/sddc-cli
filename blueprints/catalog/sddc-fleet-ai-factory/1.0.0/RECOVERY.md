# RECOVERY - sddc-fleet-ai-factory v1.0.0

PRODUCTION blueprint. Recovery procedures gated behind the staged
cutover ceremony (Phase 5 of the fleet cutover runbook).

## Backup artefacts (after each successful `apply`)

```
~/.sddc/blueprint-state/<deployment-id>/backups/
  etcd-talos_cp.snap (×3 - one per controlplane VM)
  linstor-manifest.json (per-PV linstor backup snapshot pointers)
  supermicro-fleet_node{1,2,3,4}.json (BIOS + firmware inventory)
```

Backups also flow to the configured remote target (S3/MinIO) when set
in inputs. Retention policy: last 7 successful runs.

## Pre-cutover read-only verification (Phase 1 status today)

```
sddc blueprint validate blueprints/catalog/sddc-fleet-ai-factory/1.0.0/service-template.yaml
sddc blueprint plan blueprints/catalog/sddc-fleet-ai-factory/1.0.0/service-template.yaml \
                        -i blueprints/catalog/sddc-fleet-ai-factory/1.0.0/inputs.example.yaml
```

Expected output: 8 node templates in topological order
(fleet_node{1..4} → incus_cluster → linstor_pool → talos_cp →
talos_workers → cluster). NO mutations.

## Production cutover (Phase 5 - separate ceremony)

Follow the five `--proceed`-gated steps:
1. `sddc blueprint dap-cutover import sddc-fleet-ai-factory`
2. `sddc blueprint dap-cutover dry-run-reconcile` (expect: no-op)
3. `sddc blueprint dap-cutover take-ownership --proceed`
4. `sddc blueprint dap-cutover enable-write-ops --proceed`
5. `sddc blueprint dap-cutover verify --proceed`

Reversible via `release-ownership` until step 4 completes.

## Rollback after cutover

LINSTOR evacuation runs automatically before any node-touching op
(plugin enforces `linstor node evacuate <hostname>` + wait for
Resources: 0). If `apply` fails mid-step, restore from the etcd
snapshot + LINSTOR backup manifest, then `sddc blueprint apply --resume`.

NEVER run `sddc blueprint destroy` against this deployment without
an executive sign-off paper trail.
