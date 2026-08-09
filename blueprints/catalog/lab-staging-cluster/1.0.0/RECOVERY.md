# RECOVERY - lab-staging-cluster v1.0.0

## Backup artefacts

After each successful `apply`, the engine runs `Diagnostics.backup` on
every node type that defines it. Artefacts land at:

```
~/.sddc/blueprint-state/<deployment-id>/backups/
  etcd-talos_cp.snap # talosctl etcd snapshot save
  linstor-manifest.json # per-PV linstor backup pointers
  supermicro-hw.json # BIOS config + firmware inventory
```

## Restore (lab-tier, fresh hardware)

1. Re-image the node via `sddc blueprint apply --confirm-reimage --confirm-wipe`.
2. Restore etcd: `talosctl etcd recover --from-snapshot=<...etcd-talos_cp.snap>`.
3. Re-attach LINSTOR PVs from the manifest.
4. Re-create namespaces from manifests; PVs will reattach via Piraeus CSI.

## Rollback during apply

If `apply` fails partway through, the per-step checkpoint files at
`~/.sddc/blueprint-state/<id>/checkpoints/` let you re-run with `--resume`
and skip already-completed steps. Plugins are idempotent (probe-then-act).

## Hard reset (lab only)

```
sddc blueprint destroy <deployment-id> --confirm-reimage --confirm-wipe
rm -rf ~/.sddc/blueprint-state/<deployment-id>
```

NEVER run on a `tier: prod` deployment. The engine refuses without the
production cutover ceremony anyway, but treat this as belt + braces.
