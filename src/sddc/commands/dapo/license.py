"""sddc dapo license - backup + restore DAP entitlements across rebuilds.

DAP licenses live in the postgres ``dsp_license_svc.entitlements`` table
(populated either by user-driven activation against Dell Digital Locker
or by manual SQL INSERT for offline labs). On a cluster rebuild that
table is fresh-empty and the user has to re-activate every entitlement.
For an automated re-install we want this to be transparent.

Approach:

* ``sddc dapo license backup``: dump the live entitlements rows to a
  small newline-delimited JSON snapshot, age-encrypt it, write to
  ``private/dap-licenses/<cluster>.jsonl.age`` (under .gitignore'd
  ``private/``). Idempotent - overwrites the prior backup atomically.

* ``sddc dapo license restore``: read + decrypt the snapshot, INSERT
  ON CONFLICT into the fresh dsp_license_svc DB, then rolling-restart
  ``dsp-license-svc`` so the cached entitlement set reloads.

* ``sddc dapo license show``: read-only dump of current entitlements
  to stdout (no decryption needed - just queries the live DB).

Run backup BEFORE you tear a cluster down; run restore AFTER ``sddc
dapo install`` completes (and the dsp_license_svc table schema is in
place). Both are idempotent.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import click

from sddc.config import load_cluster_config
from sddc.output import SddcError
from sddc.tools.kubectl import kubectl_cmd
from sddc.tools.talosctl import cluster_kubeconfig

from ._core import DEFAULT_DAP_CLUSTER
from ._group import dapo


def _license_dir() -> Path:
    """Age-encrypted license snapshots under the state repo's ``private/``."""
    from sddc.creds import state_root

    return state_root() / "private" / "dap-licenses"


def _age_recipient() -> str | None:
    """Same recipient as ``.credentials.env.age``, read from age public-key file."""
    pubfile = Path.home() / ".config" / "sddcinfo" / "age-key.pub"
    if not pubfile.exists():
        return None
    return pubfile.read_text().strip()


def _age_identity_file() -> Path:
    """Standard ``~/.config/sddcinfo/age-key.txt`` private key, as documented in CLAUDE.md."""
    return Path.home() / ".config" / "sddcinfo" / "age-key.txt"


def _postgres_password(kube: str, ns: str = "dapp") -> str:
    """Read the dapp/postgresql admin password from the chart secret."""
    import base64

    ok, b64, _ = kubectl_cmd(
        [
            "-n",
            ns,
            "get",
            "secret",
            "postgresql-postgresql",
            "-o",
            "jsonpath={.data.postgres-password}",
        ],
        timeout=15,
        kubeconfig=kube,
    )
    if not ok or not b64.strip():
        raise SddcError(f"could not read postgresql-postgresql secret in {ns}")
    return base64.b64decode(b64.strip()).decode().strip()


def _psql_query(
    kube: str,
    ns: str,
    db: str,
    sql: str,
    user: str = "postgres",
    timeout: int = 30,
) -> str:
    """Run a single SQL statement against the in-cluster postgresql primary."""
    import shlex

    pw = _postgres_password(kube, ns)
    cmd = f"PGPASSWORD={shlex.quote(pw)} psql -h localhost -U {shlex.quote(user)} -d {shlex.quote(db)} -At -c {shlex.quote(sql)}"
    ok, out, err = kubectl_cmd(
        ["-n", ns, "exec", "postgresql-postgresql-0", "-c", "postgresql", "--", "bash", "-c", cmd],
        timeout=timeout,
        kubeconfig=kube,
    )
    if not ok:
        raise SddcError(f"psql failed against {db}: {err.strip()[:200]}")
    return out


@dapo.group()
def license() -> None:
    """Backup/restore the DAP license entitlements table.

    \b
    Workflow on a planned cluster rebuild:
        sddc dapo license backup --cluster dap-staging      # before tear-down
        ... rebuild + sddc dapo install ...
        sddc dapo license restore --cluster dap-staging     # after install completes
    """


@license.command("show")
@click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
def license_show(cluster: str) -> None:
    """Print every entitlement row in ``dsp_license_svc.entitlements`` as JSON."""
    config = load_cluster_config(cluster=cluster)
    kube = str(cluster_kubeconfig(None if cluster == "lab-current" else cluster))
    rows = _psql_query(
        kube,
        ns="dapp",
        db="dsp_license_svc",
        sql=(
            "SELECT row_to_json(t) FROM ("
            "SELECT id, dl_entitlement_id, feature_code, org_id, status, type, "
            "model_id, lac, sales_order_ref, applicable_term_start_ts, "
            "applicable_term_end_ts, available_qty, ordered_qty, asset_type "
            "FROM entitlements ORDER BY id) t;"
        ),
    )
    if not rows.strip():
        click.echo(f"  (no entitlements in {cluster} dsp_license_svc.entitlements)")
        return
    for ln in rows.splitlines():
        ln = ln.strip()
        if ln:
            click.echo(ln)


@license.command("backup")
@click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
def license_backup(cluster: str) -> None:
    """Snapshot entitlements → age-encrypted file under ``private/dap-licenses/``."""
    recipient = _age_recipient()
    if not recipient:
        raise SddcError(
            "age public key not found at ~/.config/sddcinfo/age-key.pub - "
            "license backup needs the same key as .credentials.env.age"
        )
    config = load_cluster_config(cluster=cluster)
    kube = str(cluster_kubeconfig(None if cluster == "lab-current" else cluster))

    rows = _psql_query(
        kube,
        ns="dapp",
        db="dsp_license_svc",
        sql=("SELECT row_to_json(t) FROM (SELECT * FROM entitlements ORDER BY id) t;"),
    )
    lines = [ln for ln in rows.splitlines() if ln.strip()]
    if not lines:
        click.echo(f"  (entitlements table empty for {cluster} - nothing to back up)")
        return

    out_dir = _license_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"{cluster}.jsonl.age"
    plaintext = "\n".join(lines) + "\n"

    proc = subprocess.run(
        ["age", "-r", recipient, "-o", str(out_file)],
        input=plaintext,
        text=True,
        capture_output=True,
        timeout=30,
    )
    if proc.returncode != 0:
        raise SddcError(f"age encrypt failed: {proc.stderr.strip()[:300]}")
    out_file.chmod(0o600)
    click.echo(f"  backed up {len(lines)} entitlement(s) → {out_file}")


@license.command("restore")
@click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
@click.option(
    "--restart-svc/--no-restart-svc",
    default=True,
    help="Rolling-restart dsp-license-svc after INSERTs so its cache reloads.",
)
def license_restore(cluster: str, restart_svc: bool) -> None:
    """Decrypt + replay the entitlements snapshot into a fresh install."""
    backup_file = _license_dir() / f"{cluster}.jsonl.age"
    if not backup_file.exists():
        raise SddcError(f"no backup found at {backup_file} - run `sddc dapo license backup` first")

    identity = _age_identity_file()
    if not identity.exists():
        raise SddcError(f"age identity file missing at {identity}")
    proc = subprocess.run(
        ["age", "-d", "-i", str(identity), str(backup_file)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        raise SddcError(f"age decrypt failed: {proc.stderr.strip()[:300]}")
    rows = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
    if not rows:
        click.echo("  (snapshot empty - nothing to restore)")
        return

    config = load_cluster_config(cluster=cluster)
    kube = str(cluster_kubeconfig(None if cluster == "lab-current" else cluster))

    n_done = 0
    n_skipped = 0
    for row in rows:
        ent_id = row.get("id")
        if not ent_id:
            n_skipped += 1
            continue
        # Idempotent: ON CONFLICT (id) DO NOTHING.
        cols = sorted(k for k, v in row.items() if v is not None)
        vals = []
        for col in cols:
            v = row[col]
            if isinstance(v, str):
                vals.append("'" + v.replace("'", "''") + "'")
            elif v is None:
                vals.append("NULL")
            else:
                vals.append(str(v))
        sql = (
            "INSERT INTO entitlements ("
            + ", ".join(cols)
            + ") VALUES ("
            + ", ".join(vals)
            + ") ON CONFLICT (id) DO NOTHING;"
        )
        _psql_query(kube, ns="dapp", db="dsp_license_svc", sql=sql)
        n_done += 1
    click.echo(f"  restored {n_done} entitlement(s), {n_skipped} skipped")

    if restart_svc and n_done:
        ok, _, err = kubectl_cmd(
            ["-n", "dapp", "rollout", "restart", "deployment", "dsp-license-svc"],
            timeout=30,
            kubeconfig=kube,
        )
        if ok:
            click.echo("  dsp-license-svc Deployment rolled (cache reload)")
        else:
            click.echo(f"  WARNING: dsp-license-svc rollout-restart failed: {err.strip()[:120]}")
