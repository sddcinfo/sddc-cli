# Multi-host: how `sddc` behaves across the three targets

`sddc` manages more than the GB10 appliance. Three host profiles exist on three
independent axes (OS, CPU arch, accelerator), and the same commands adapt to
whichever box they run on. This is the sddc-cli side of the framework;
meeting-scribe carries its own `docs/host-profiles.md` for the app side, and the
two read the SAME machine file so they never disagree.

| Profile        | OS     | Arch    | Accelerator | GPU arbitration            |
| -------------- | ------ | ------- | ----------- | -------------------------- |
| gb10           | Linux  | aarch64 | sm_121      | `sddc k3s mode` (autosre latch) |
| linux-server   | Linux  | x86_64  | sm_86       | `sddc scribe mode` (box flock broker) |
| macos (future) | Darwin | arm64   | metal       | native MLX, launchd (not yet built) |

## Detection is fail-closed and identity-gated

`src/sddc/host_profile.py` resolves the profile from the SINGLE machine source
`/etc/sddc/host-profile` (written at install), the same file meeting-scribe
reads. Rules:

- The gb10 profile unlocks appliance mutations (GPU-mode, radio, BMC,
  provisioning), so it is selectable ONLY when the immutable DMI+arch identity
  says GB10. Configuration can preserve or reduce a host's posture, never
  elevate an unrelated box to gb10.
- `SDDC_HOST_PROFILE` is honored only when it agrees with the machine file; a
  disagreement, or an unknown value, is a hard error (`HostProfileError`).
- `require_host(*allowed, feature=...)` gates a command that mutates the LOCAL
  host, exiting cleanly when the box is the wrong profile. It is deliberately
  NOT applied to the `gb10` command group as a whole, because that group also
  manages a REMOTE gb10 over SSH (`bootstrap --remote`, connection options), and
  a blanket local-host gate would wrongly refuse remote management.
- Reads fall back to the immutable identity on a misconfiguration rather than
  crash (see `gpu.py` `_host_profile_name`): a diagnostic never dies on a bad
  config, but a mutation still refuses.

## The admin console is one control plane, host-aware

`sddc gb10 admin` and the host-neutral alias `sddc admin` serve the same `:4443`
console. Off the gb10 appliance it degrades to its host-neutral cards:

- `src/sddc/admin_console/host_gate.py` holds the committed `GB10_ONLY_PREFIXES`
  matrix and a middleware that 403s an appliance-only route (radio, provision,
  firmware, GPU-mode, WARP/WAN, self-update, remote) on a non-gb10 host. This is
  server-side enforcement before job creation, not just app.js hiding: a hidden
  card is still a reachable URL. Matching is segment-aware, so `/api/admin/host`
  never catches the host-neutral `/api/admin/host-profile` endpoint.
- `GET /api/admin/host-profile` reports the profile so `app.js` hides the
  appliance-only cards and the GPU-mode pill off gb10.
- Host-neutral cards stay live everywhere: system status, security, k3s topology
  (k3s runs on a linux-server too), jobs.

## GPU arbitration per host

The two Linux boxes serialize GPU tenants differently, on purpose:

- gb10 uses `sddc k3s mode` (coder/dedicated/imagegen/splat/aidp), which drives
  the autosre latch and drains the unified memory pool via nvidia-smi. `scribe`
  is an alias for the shared `coder` baseline there.
- linux-server (amd-gaming) has no autosre latch. Its box GPU mutex is a flock
  on `/run/lock/amd-gpu.lock` held by a systemd transient unit
  (`tools/gpu_broker.py`), shared with aidp: whichever wins the flock owns the
  card. `sddc scribe mode {on,off,status,ensure}` is the transactional switch:
  - `on` is failure-atomic: it journals the pre-transition state first, pauses
    aidp only if it was live, takes the lease behind an ACQUIRE-side drain fence
    (the card must show no foreign compute procs, else it fails closed and
    releases the lease), starts the scribe backends, probes `/v1/models`, and
    rolls back on any failure (`--keep-failed` to inspect instead).
  - `off` restores ONLY the tenants that were active before `on` (per the
    journal), never an unconditional aidp resume.
  - `ensure` is the boot reconciler: it converges to the journalled target, and
    a scribe-primary box with no journal defaults to scribe.

The netfilter concern is a warn-only port/holder preflight, not a DNAT scanner:
the svclb port hijack that caused past outages is PREVENTED at the k3s config
(`disable: [traefik, servicelb]`) and self-healed by the meeting-scribe net
daemon, so there is nothing to repair at scribe-mode time.

## macOS (future)

The `macos` profile branch already exists in `host_profile.py` (Darwin identity,
metal accelerator, launchd service manager). Serving on macOS is native MLX over
an OpenAI-compatible HTTP endpoint (a container on a Mac is a Linux VM with no
Metal access), the same URL-only contract the app already uses, so the app needs
no change. Two host-specific pieces remain unbuilt until there is a real macOS
box: a launchd unit renderer (systemd has no launchd analogue), and a GPU-lease
holder that survives without the Linux flock/systemd-transient mechanism.

Deliberately NOT built yet: a shared systemd/launchd ServiceSpec library. There
are too few unit-generating call sites to justify the abstraction; the real
macOS port (or a third consumer) is the trigger to add it, not before.
