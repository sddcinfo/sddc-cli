# sddc-cli

The `sddc` management CLI: BMC/Redfish, Incus, Linstor, Talos, k3s, GB10, DAP,
repo-audit. CODE only; STATE/CONFIG (cluster topology, secrets, provisioning/)
lives in the state repo (the `sddcinfo` monorepo), resolved via
`creds.state_root()` (`SDDC_STATE_DIR` env, else `.age-recipients` walk-up).

- Work on `dev`; PR `dev` to `main` for normal development. No `feature/*` (pre-push
  + ruleset refuse them). The public mirror is released via `sddc release publish-all`
  (the fixed, sanctioned path), which intentionally aligns `main` from `dev` and
  wipe-and-republishes; that direct main-align is documented behavior for the mirror,
  not a bypass to be re-routed.
- Push with `sddc repo push`, never bare `git push`: it serializes pushes with a
  per-clone lock (parallel sessions race the pre-push suite otherwise) and refuses
  non-dev branches and non-private origins before any network round-trip.
- Identity `sddc.info <sddc@sddc.info>`; GitHub via `GH_TOKEN`.
- Setup: `python bootstrap.py` (editable install + `core.hooksPath`).
- Checks (pre-commit/pre-push/CI via `scripts/run_checks.py`): `sddc lint`,
  `sddc test`, `sddc precommit`, `sddc repo audit ceiling`.
- `blueprints/` is bundled here; bulk artifacts go to `/data/sddc-*` once public.

## Writing conventions

Everything committed must read as human-written, in comments and docstrings as
much as in user-facing strings:

- No em-dashes or en-dashes. Use a comma, a colon, or parentheses.
- No AI-speak: skip stock hype words and filler openers; write plainly.
- No decorative emoji (functional UI glyphs are fine).
- No hand-authored code file over 1000 lines. Split into modules.
- No noise comments: never narrate the next line ("# Build the payload") and
  never commit commented-out code (ruff ERA enforces the latter). Comments
  say why, not what.

This repo hosts the gate itself: `sddc repo audit prose --fix` strips dashes and
emoji (reword AI-speak and delete narration comments by hand), and
`sddc repo audit ceiling` checks file size.

## Appliance layout (GB10)

On a provisioned GB10 the public repos are cloned to `/data/repos/<name>`, and
`sddc` runs from a venv there. Sibling-repo and Helm-chart resolvers
(`commands/k3s/_repos.py`, `commands/gb10_serve_common.py`) prefer that layout
(honoring `MEETING_SCRIBE_REPO_ROOT`) before the legacy `~`/`/opt` candidates.

## GB10 admin console (`sddc gb10 admin`, :4443)

The unified appliance control plane: a host `systemctl --user` FastAPI/uvicorn
service on `:4443` (TLS, SANs cover every host IP). It owns auth (the appliance
password `DellMeetingAdmin<pin>` + one HMAC cookie, no throttle/CSRF/session
store: a single-tenant POC box) and the durable job runner; status reads are
ephemeral shell-outs (`--json`), mutations run as durable transient systemd
units (`sddc-admin-job-<id>`), single-flighted by one global lock, so they
survive a browser disconnect or a console restart and re-attach by job id.

- `admin_console/`: `app.py` (factory + sign-in panel), `auth.py`, `jobs.py`,
  `serve.py`/`tls.py`, `cli_exec.py`/`probes.py`/`stream.py`, and `routes/`
  (gpu, control = k3s/imagegen/host, jobs, warp_proxy, ppt, observability,
  system, provision, wan_proxy). WARP egress has no native route: warp_proxy
  forwards /api/admin/warp/* to the net daemon (wgcf), same as wan_proxy.
- Cards: native cards (system/gpu/k3s/host/ppt/security/jobs) are built by
  `static/js/app.js`; provision + WAN reuse the ported net-daemon cards
  (`admin-provision-card.js`, `admin-wan-card*.js`) against static skeletons in
  `shell.html`. `static/css/console.css` (loaded after `admin.css`) lays the
  cards out as a responsive grid (`#cards` is `display:contents` so native +
  skeleton cards share one grid; k3s/network/provision take the full row) and
  styles the k3s topology card. Every class app.js emits MUST exist in
  `admin.css` OR `console.css` (`test_admin_console_static_classes.py` unions
  both and guards this: the `nd-log` class of bug shipped an unstyled UI).
  After a static change, render it in a real browser, not just curl
  (`scripts/admin_console_shot.py` screenshots + measures the grid; set
  `ADMIN_SHOT_URL`/`ADMIN_SHOT_PASSWORD` to point it at the live `:4443`).
- The k3s card is the full cluster picture (nodes, workloads grouped by
  namespace, services, Helm releases), backed by `sddc k3s topology --json`
  via `/api/admin/k3s/topology`. GPU shows as `runtimeClassName: nvidia`
  (the passthrough model has no schedulable `nvidia.com/gpu`), and a Succeeded
  pod counts as done, not a fault.
- Lifecycle: `sddc gb10 admin install|up|down|restart|status|logs`;
  `password show` prints the login.

### WAN coupling + the :4443 cutover

WAN/Wi-Fi/portal stays in the meeting-scribe net daemon (its live STA/AP/portal
state can't move). With `SCRIBE_NET_WAN_OPS=1` the daemon serves the `admin_wan`
router on `127.0.0.1:4480` (no TLS, loopback = the trust boundary); the console
`wan_proxy` route forwards `/api/admin/wan/*` there after its own auth check
(`SDDC_ADMIN_WAN_OPS_URL` overrides the target). The net daemon releases its
public `:4443` listener with `SCRIBE_NET_DISABLE_ADMIN=1` so this console owns
it. `sddc gb10 admin cutover verify` checks ownership + WAN-ops reachability;
`cutover plan` prints the operator steps (the net daemon is a delladmin user
service that owns the AP, so its restart is operator-run, not scripted here).

## GB10 port / mode ownership contract

The GB10 shares one MT7925 radio and a fixed port set between meeting-scribe and
splatfarm; one heavy consumer is active at a time (`sddc k3s mode`). The contract:

| Port | Owner | When |
|------|-------|------|
| 4443 | `sddc gb10 admin` console | ALWAYS, every mode (the invariant) |
| 443  | the active mode's web UI: `meeting-scribe.service`, or the splatfarm viewer in splat mode | always the current mode's UI on `https://<box>/` |
| 80   | captive of the radio owner: `meeting-scribe-net` or `splatfarm-captive`, never both | per `/run/splatfarm/radio-claimed` |
| 4480 | net-daemon WAN-ops (loopback) | during the :4443 cutover |

Consequences worth not re-learning the hard way:

- In **splat mode** the meeting-scribe units (`meeting-scribe.service` and
  `meeting-scribe-net.service`) are **intentionally inactive** (they
  condition-skip via preflight EXIT_SKIP=2, shown as inactive/condition, NOT
  failed). A down meeting-scribe in splat mode is CORRECT, not an outage.
- `sddc gb10 doctor` prints mode + live port owners + a coherence verdict with a
  fix per issue. `sddc gb10 admin verify` asserts the :4443 invariant.
- Switch modes only with `sddc k3s mode <name>` (it coordinates the radio +
  service handoff and reports a coherence verdict). `sddc splatfarm ap up` refuses
  mid-handoff while meeting-scribe still owns the radio (use `--force` to override),
  so it can't leave the half-state that crash-looped the net daemon on :80.

## Remote support over Cloudflare Zero Trust (`sddc remote`)

On-demand SSH support into a remote box from one admin device. Disabled = the
cloudflared connector is not running = no inbound presence, so it can never be
started remotely; only a local human enables it from the box's :4443 panel
(never routed into the tunnel). Two layers + a PIN: Cloudflare Access for
Infrastructure (admin WARP device, serial-number posture allow-list scoped to
the admin's Dell tag) at the edge; a dedicated loopback-only cert-only sshd at
the box (TrustedUserCAKeys = Cloudflare SSH CA, host cert from our host CA); and
a 6-digit out-of-band PIN enforced server-side by a root-owned `sddc-remote-ctl`
behind a `ForceCommand` gate (constant-time, attempt-capped, fail-closed,
flock-serialized).

- `src/sddc/cloudflare/`: ported Zero Trust layer (CFClient dual-auth,
  TunnelManager, AccessManager incl. Access-for-Infra targets / gateway CA /
  serial posture). Legacy DNS/Turnstile/Workers stay in `_legacy.py`.
- `src/sddc/remote/`: `ctl_impl.py` + `gate_impl.py` (stdlib-only, copied to
  `/usr/local/lib/sddc` so they survive a repo re-clone), `paths.py` (box state
  in `/etc/ssh/rs` + `/etc/sddc/remote` + tmpfs `/run/sddc-remote`, NOT under
  `repos/`), `connector.py` (sshd/units/sudoers), `bundle.py`, `enroll.py`
  (admin CF reconcile + sealed per-box bundle, no API token), `admin.py`
  (singleton serial, registry, strict-host-key connect).
- CLI: `sddc remote enroll|box-setup|support {enable,disable,status}|admin
  {init,rotate,list,connect}|bootstrap`. Egress (WARP) is wgcf, not a WARP
  client: `sddc gb10 warp up|down|status|setup|license`; `warp zt remove` is a
  transitional cleanup that uninstalls a legacy Zero Trust client.
- Console: the native `remote-card` + `routes/remote.py` (`/api/admin/remote/*`).
- Bootstrap stands this lifeline up FIRST (before model pre-cache);
  `sddc remote bootstrap` is idempotent + preserve-active so a re-bootstrap never
  drops a live session.
