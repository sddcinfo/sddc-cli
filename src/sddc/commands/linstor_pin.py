"""Diskful-local replica pinning for LINSTOR-backed Incus volumes.

Split out of ``linstor.py`` so both modules stay under the 1000-line hard
limit. This is the "diskful-local pinning" concern: converging a single
disposable-VM volume to one local diskful replica so its I/O bypasses DRBD
network replication.

For a disposable single-consumer VM (e.g. the DAP image-loader runner),
DRBD network replication is pure overhead: a *diskless* consumer doing
synchronous writes to remote replicas caps throughput at the replication
link speed (~48 MB/s on this 1 GbE-class fabric), which blows the EO
image loader's hard-coded 2400 s completion deadline. The fix is one
diskful replica pinned to the node the VM runs on, so every I/O is local
NVMe - no network, no sync replication.

Incus's linstor driver stamps every resource-definition with
  Aux/Incus/name = incus-volume-<incus volume name>
  Aux/Incus/type = <virtual-machines|custom|...>
which is the stable handle we resolve on (no name-hash guessing).

``_linstor_ctl`` (and the ``time`` module it sleeps on) are resolved from
the parent ``linstor`` module at call time so the existing test patches
(``patch.object(linstor_mod, "_linstor_ctl", ...)``) keep working.
"""

import click

from sddc.commands import linstor as _parent
from sddc.output import SddcError


def _linstor_ctl(args, timeout=30):
    """Proxy to the parent module's controller CLI runner (patch-friendly)."""
    return _parent._linstor_ctl(args, timeout=timeout)


def _table_cells(line):
    """Split a (``--no-color``) linstor table row into trimmed non-empty cells."""
    return [c.strip() for c in line.split("|") if c.strip() != ""]


def _rd_for_incus_volume(volume_name, vol_type="virtual-machines", timeout=30):
    """Resolve the LINSTOR resource-definition backing an Incus volume.

    Returns ``(resource_name, None)`` or ``(None, error_str)``. Match is on
    the ``Aux/Incus/*`` properties Incus stamps - a documented, stable
    mapping rather than a guessed name hash.
    """
    ok, out, err = _linstor_ctl(["--no-color", "resource-definition", "list"], timeout=timeout)
    if not ok:
        return None, f"resource-definition list failed: {(err or '').strip()[:200]}"
    want = f"incus-volume-{volume_name}"
    candidates = []
    for line in out.splitlines():
        if "incus-volume-" not in line:
            continue
        name = next((c for c in _table_cells(line) if c.startswith("incus-volume-")), None)
        if name and name not in candidates:
            candidates.append(name)
    for rd in candidates:
        pok, pout, _ = _linstor_ctl(["--no-color", "resource-definition", "list-properties", rd], timeout=timeout)
        if not pok:
            continue
        props = {}
        for line in pout.splitlines():
            kv = _table_cells(line)
            if len(kv) == 2 and kv[0] != "Key":
                props[kv[0]] = kv[1]
        if props.get("Aux/Incus/name") == want and props.get("Aux/Incus/type") == vol_type:
            return rd, None
    return None, f"no resource-definition with Aux/Incus/name={want} type={vol_type}"


def _resource_node_states(res, timeout=30):
    """Return ``{node: state}`` for a resource (state e.g. UpToDate/Diskless)."""
    ok, out, _ = _linstor_ctl(["--no-color", "resource", "list"], timeout=timeout)
    states = {}
    if not ok:
        return states
    for line in out.splitlines():
        cells = _table_cells(line)
        # ResourceName Node Layers Usage Conns State CreatedOn
        if len(cells) >= 6 and cells[0] == res:
            states[cells[1]] = cells[5]
    return states


def _wait_uptodate(res, node, timeout=420, interval=6):
    """Block (bounded) until ``res`` on ``node`` reports UpToDate."""
    deadline = _parent.time.time() + timeout
    while _parent.time.time() < deadline:
        if "UpToDate" in _resource_node_states(res).get(node, ""):
            return True
        _parent.time.sleep(interval)
    return "UpToDate" in _resource_node_states(res).get(node, "")


def pin_diskful_local(
    volume_name,
    target_node,
    storage_pool="nvme-pool",
    vol_type="virtual-machines",
    sync_timeout=420,
    echo=lambda *_a, **_k: None,
):
    """Converge an Incus volume to ONE diskful replica on ``target_node``.

    Idempotent: ensures ``target_node`` is diskful (toggle-disk an existing
    diskless assignment, or create one), waits for it to be UpToDate, then
    deletes every other replica. Returns ``(ok, detail)``.
    """
    res, err = _rd_for_incus_volume(volume_name, vol_type)
    if not res:
        return False, err
    states = _resource_node_states(res)
    if not states:
        return False, f"{res}: no resource assignments found"
    here = states.get(target_node, "")

    # 1. Ensure target_node holds a diskful replica.
    if "UpToDate" in here:
        echo(f"  {res}: {target_node} already diskful (UpToDate)")
    elif here and "Diskless" not in here and "Disk" in here:
        echo(f"  {res}: {target_node} already diskful ({here})")
    elif here:  # present but diskless -> convert in place
        echo(f"  {res}: converting {target_node} diskless->diskful")
        tok, _, te = _linstor_ctl(
            ["resource", "toggle-disk", target_node, res, "--storage-pool", storage_pool],
            timeout=120,
        )
        if not tok and "already" not in (te or "").lower():
            return False, f"toggle-disk {target_node} failed: {(te or '').strip()[:200]}"
    else:  # no assignment on target -> add a diskful one
        echo(f"  {res}: creating diskful replica on {target_node}")
        cok, _, ce = _linstor_ctl(
            ["resource", "create", target_node, res, "--storage-pool", storage_pool],
            timeout=120,
        )
        if not cok and "already" not in (ce or "").lower():
            return False, f"resource create {target_node} failed: {(ce or '').strip()[:200]}"

    # 2. Local replica MUST be fully synced before we drop the others.
    if not _wait_uptodate(res, target_node, timeout=sync_timeout):
        return False, f"{res}: {target_node} did not reach UpToDate within {sync_timeout}s"
    echo(f"  {res}: {target_node} UpToDate (local diskful)")

    # 3. Delete every OTHER replica -> exactly one local copy, zero peers.
    for node in [n for n in _resource_node_states(res) if n != target_node]:
        dok, _, de = _linstor_ctl(["resource", "delete", node, res], timeout=120)
        if dok or "not found" in (de or "").lower():
            echo(f"  {res}: removed replica on {node}")
        else:
            echo(f"  WARNING: could not delete {res} on {node}: {(de or '').strip()[:160]}")

    final = _resource_node_states(res)
    detail = f"{res}: " + ", ".join(f"{n}={s}" for n, s in sorted(final.items()))
    return set(final) == {target_node}, detail


@_parent.linstor.command(name="pin-local")
@click.option(
    "--volume",
    default="dap-runner",
    show_default=True,
    help="Incus volume name (without the incus-volume- prefix).",
)
@click.option("--type", "vol_type", default="virtual-machines", show_default=True)
@click.option(
    "--node",
    "target_node",
    default="node1",
    show_default=True,
    help="Node that must hold the single diskful replica.",
)
@click.option("--storage-pool", default="nvme-pool", show_default=True)
def pin_local(volume, vol_type, target_node, storage_pool):
    """Force an Incus volume to one diskful replica on --node (idempotent).

    \b
    Eliminates DRBD network replication for a disposable single-consumer
    VM: all I/O becomes local NVMe. Safe to re-run - converges to exactly
    one diskful replica on --node and removes the rest.
    """
    ok, detail = pin_diskful_local(volume, target_node, storage_pool=storage_pool, vol_type=vol_type, echo=click.echo)
    click.echo(("pin-local OK - " if ok else "pin-local INCOMPLETE - ") + detail)
    if not ok:
        raise SddcError(detail)
