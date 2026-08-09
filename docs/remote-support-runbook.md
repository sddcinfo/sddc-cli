# Remote support runbook

How to let the support engineer (the one admin device) open a session into a
customer GB10. The whole point of this runbook: the customer side is **two
commands**, and the engineer side is **one**. Nothing else.

## Customer side (on the box)

```bash
sudo bash bootstrap.sh        # sets up everything (idempotent, safe to re-run)
sddc remote support enable    # prints a 6-digit PIN; read it to your support contact
```

Then read the PIN out. That is the entire customer procedure.

`enable` is deliberately separate from `bootstrap.sh`: support has zero inbound
presence until a human turns it on (the cloudflared connector is not running and
the admin key is not armed while disabled), so it cannot be folded into boot.
The session lasts 4 h (hard TTL) or 1 h idle, whichever comes first; `enable`
only prints the PIN once the tunnel has actually reached the edge, so a PIN in
hand always means the box is reachable.

### What `bootstrap.sh` does automatically (so you never do it by hand)

`_install_box_system` runs on every bootstrap and converges:

- registration: a fresh box self-onboards via `onboard.sddc.info`; an existing
  box migrates (signed recovery) to the current `<tag>-rs.sddc.info` hostname
  (one label, so the zone's Universal SSL `*.sddc.info` cert covers it).
- cloudflared: installed and **version-checked** for `--token-file`; the
  connector unit launches `cloudflared tunnel --metrics <addr> run --token-file`
  (the `--metrics` flag is tunnel-level, before `run`).
- the isolated support sshd unit (`RuntimeDirectory=sshd`, config validated,
  host-key perms healed) + the connector unit (token presence checked).
- the `rsupport` account: created **and unlocked** (`usermod -p '*'`; `useradd`
  leaves it locked, which sshd `UsePAM no` refuses even for key auth).
- sudoers: the bootstrap-written file is minimal (console arm/inspect +
  `rsupport verify-pin`). The full-sudo grant the engineer needs is **not** here.

### The full-sudo grant is session-scoped (written by the ctl, not by bootstrap)

`rsupport`'s `NOPASSWD: ALL` lives in a separate drop-in
(`/etc/sudoers.d/sddc-remote-session`) that the root-owned ctl writes on
`enable` and removes on every teardown (disable, idle, TTL, attempt-exhaust). Two
reasons, both learned the hard way:

- **Robustness.** The grant no longer depends on a bootstrap-time file write. The
  field defect (2026-06-13) was a box re-bootstrapped while a session was live:
  the preserve-active path ran with `units=False`, so the engine code refreshed
  but the sudoers never did, and the grant never landed. Now every `enable`
  (root, via the console sudo rule) re-establishes the grant, so a stale or
  skipped bootstrap can never strand it. `enable` also now re-asserts the units +
  sudoers even with a live session (non-disruptive).
- **Least privilege.** `rsupport` has root only while a session is live, not
  permanently on disk. The ctl validates the drop-in with `visudo -cf` before it
  lands (a malformed file in `/etc/sudoers.d` breaks sudo for everyone), writes
  it 0440, and audits `sudo-grant` / `sudo-revoke` / `sudo-grant-failed`.

To verify on-box during a session: `sddc remote support status` reports
`session_sudo: true` while active, and the `sddc remote support audit` trail
shows the grant/revoke events.

## Engineer side (on the admin device)

```bash
sddc remote admin list                       # confirm the box is calling_in: true
sddc remote admin exec <tag> -c '<command>'  # non-interactive; PIN via --pin or SDDC_REMOTE_PIN
# or, interactive shell:
sddc remote admin connect <tag>              # type the PIN at the prompt
```

`exec` is the scriptable path: it presents the admin SSH key + the connect
service token (via `TUNNEL_SERVICE_TOKEN_ID`/`_SECRET`, which is what
`cloudflared access ssh` reads) and feeds the PIN on stdin. With the sudoers
grant above, commands can use `sudo`.

## If `enable` will not produce a PIN

Run `sddc remote support diagnose` on the box. It reports each unit's state, the
connector `/ready` probe, the sshd listener, and the session snapshot. The
historical failure modes (all fixed, listed so the symptoms are recognizable):

- connector crashloop -> stale cloudflared, or `--metrics` after `run`.
- `enable` refuses -> box not registered (re-run bootstrap.sh with internet).
- `Permission denied (publickey)` on connect -> `rsupport` account locked.
- `websocket: bad handshake` -> wrong service-token env name on the admin side.
- `tls: handshake failure` -> hostname not covered by an edge cert.

## Reproducing the box-side auth without a customer

`sudo python scripts/remote_box_selftest.py` stands up the real sshd (StrictModes
on, real `rsupport` user, real perms) and prints sshd's auth log, so a failure is
read, not guessed. `scripts/remote_loopback_rehearsal.py` covers the gate/PIN
logic without root.
