// GB10 Admin console: native control cards (GPU mode, k3s, host, jobs), built
// with the real net-daemon-admin classes from admin.css so they match the rest
// of the appliance UI. Per-card identity is an `id` (e.g. #gpu-card); every
// CSS *class* used here exists in admin.css (the static-class guard test pins
// this, which is what caught the earlier invented-class `nd-log` regression).
"use strict";

const TERMINAL = ["succeeded", "failed", "interrupted"];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function api(path, opts = {}) {
  const init = { credentials: "same-origin", headers: {}, ...opts };
  if (init.method && init.method !== "GET") init.headers["Content-Type"] = "application/json";
  const resp = await fetch(path, init);
  if (resp.status === 401) {
    // Session expired: reload `/`, which re-renders the sign-in panel. This
    // console does not serve a `/auth` route, so never redirect there.
    location.reload();
    throw new Error("unauthorized");
  }
  return resp;
}
const get = async (p) => (await api(p)).json();
const post = async (p, body) => api(p, { method: "POST", body: JSON.stringify(body || {}) });

// The pill `data-state` values the stylesheet actually paints.
const CSS_STATES = new Set([
  "ok", "warn", "loading", "full", "on", "up", "portal", "limited", "none",
  "off", "down", "error", "idle", "booting", "active", "mismatch", "unknown",
]);

// Map a job/status/mode string to a pill `data-state`. A value that is already
// a painted state passes through; the rest map to the nearest painted token, so
// a pill is never unstyled.
function pillState(s) {
  if (CSS_STATES.has(s)) return s;
  switch (s) {
    case "succeeded": case "ready": case "shared": case "reachable":
      return "ok";
    case "failed": case "interrupted":
      return "error";
    case "running":
      return "active";
    case "dedicated":
      return "limited";
    case "imagegen":
      return "idle";
    case "limbo":
      return "mismatch";
    default:
      return "unknown";
  }
}

function el(tag, attrs = {}, ...kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else node.setAttribute(k, v);
  }
  for (const kid of kids) node.append(kid);
  return node;
}

// A card shell in the real design: section.settings-section#<id> with a
// provision-header (title h4 + provision-headline) and a provision-status-pills
// block holding the status pill.
// Every card has the SAME anatomy: a header of just `title` (left) + status
// `pill` (right), then a one-line description/status (`headline`) as the first
// body row, then the card's content. Keeping the header to title+pill (and the
// description always in the body) is what makes the cards read consistently.
function cardSection(id, title, pill, headline) {
  const header = el("header", { class: "provision-header" },
    el("div", { class: "provision-header-title" }, el("h4", { text: title })),
    el("div", { class: "provision-status-pills" }, pill));
  const card = el("section", { class: "settings-section", id }, header);
  if (headline) card.append(headline);
  return card;
}

const statusPill = (state, text) =>
  el("span", { class: "nd-status-pill", "data-state": state, text });

async function followJob(jobId, pre, pill) {
  pollJobStatus(jobId, pill);
  try {
    const resp = await api(`/api/admin/jobs/${jobId}/log`);
    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 4;
      pre.textContent += dec.decode(value, { stream: true });
      if (atBottom) pre.scrollTop = pre.scrollHeight;
    }
  } catch (e) {
    /* disconnect is fine; the job keeps running and re-attaches on refresh */
  }
}

async function pollJobStatus(jobId, pill) {
  for (;;) {
    let rec;
    try {
      rec = await get(`/api/admin/jobs/${jobId}`);
    } catch (e) {
      return;
    }
    pill.textContent = rec.status;
    pill.setAttribute("data-state", pillState(rec.status));
    if (TERMINAL.includes(rec.status)) return;
    await sleep(2000);
  }
}

// On reload, re-attach the log/pill to any mutating job still running (so a
// refresh mid-run reconnects to live output instead of going blank).
async function reattachRunning(name, pre, pill) {
  let jobs;
  try {
    jobs = (await get("/api/admin/jobs")).jobs || [];
  } catch (e) {
    return false;
  }
  const live = jobs
    .filter((j) => j.status === "running" && (j.label || "").startsWith(`${name}:`))
    .slice(-1)[0];
  if (!live) return false;
  pre.hidden = false;
  pre.textContent = "";
  followJob(live.id, pre, pill);
  return true;
}

// The GPU-mode card lives in admin-mode-panel.js (the merged mode panel:
// switcher + active-mode detail + the header app link). It self-mounts into
// #cards after this file runs, like the other admin-*.js cards.

// Friendly button labels for the slug-y control-card action verbs.
const ACTION_LABELS = {
  "firmware-apply": "Apply firmware",
  "apt-ensure": "Update packages",
};

// Generic control card (host): a description, a status read, and a row of
// mutating actions, each run as a durable job whose log streams into the pre.

function controlCard(name, title, actions, destructive, description) {
  const pill = statusPill("loading", "...");
  const headline = el("p", { class: "provision-headline", text: description || "" });
  const card = cardSection(`${name}-card`, title, pill, headline);
  const status = el("pre", { class: "provision-events-log" });
  const log = el("pre", { class: "provision-events-log", hidden: "" });
  card.append(status);

  async function refresh() {
    try {
      const r = await get(`/api/admin/${name}/status`);
      status.textContent = (r.text || "").trim() || "(no status)";
      // Subsystems with a structured status drive the pill from real health;
      // text-only ones just show "ready".
      const state = r.state || "ready";
      pill.textContent = state;
      pill.setAttribute("data-state", pillState(state));
    } catch (e) {
      status.textContent = "(status unavailable)";
      pill.textContent = "error";
      pill.setAttribute("data-state", "error");
    }
  }

  const row = el("div", { class: "wan-add-actions" });
  // Exactly one dark primary per card = the FIRST action (the card's main one);
  // every other action is a light secondary. The destructive flag governs the
  // confirm dialog below, NOT the colour, so even an all-state-changing card
  // (e.g. the GPU mode switches) still has one clear primary instead of going
  // all-light. Keeps "dark = the main thing to click" consistent everywhere.
  let primaryTaken = false;
  for (const act of actions) {
    const danger = destructive.includes(act);
    const isPrimary = !primaryTaken;
    primaryTaken = true;
    const b = el("button", { class: isPrimary ? "btn-primary" : "btn-ghost" },
      document.createTextNode(ACTION_LABELS[act] || act));
    b.onclick = async () => {
      if (danger && !(await confirmDialog(title, `${act}? This changes appliance state.`, { confirmLabel: act, destructive: true }))) return;
      b.disabled = true;
      try {
        const resp = await post(`/api/admin/${name}/${act}`, danger ? { confirm: true } : {});
        const r = await resp.json();
        if (resp.status === 409) return alertDialog("Busy", `A mutating job is running (${r.running_job}).`);
        if (!resp.ok) return alertDialog("Action failed", String(r.error || resp.status));
        log.hidden = false;
        log.textContent = "";
        await followJob(r.job_id, log, pill);
        refresh();
      } finally {
        b.disabled = false;
      }
    };
    row.append(b);
  }
  card.append(row, log);
  refresh();
  reattachRunning(name, log, pill);
  setInterval(refresh, 15000);
  return card;
}

// Job activity feeds the TOPBAR indicator (there is no dedicated Jobs card):
// poll the durable jobs and report how many are running so the header reflects
// live work. The per-action cards already stream their own job's log inline.
function pollTopbarJobs(setJobs) {
  async function refresh() {
    try {
      const r = await get("/api/admin/jobs");
      const running = (r.jobs || []).filter((j) => j.status === "running").length;
      setJobs(running);
    } catch (e) {
      /* unauth handled in api() */
    }
  }
  refresh();
  setInterval(refresh, 5000);
}

function setPill(pill, text, state) {
  pill.textContent = text;
  pill.setAttribute("data-state", pillState(state));
}

// System status lives in the TOPBAR (not a card): the at-a-glance facts an
// operator wants first - is the meeting app up, what MODE the GPU is in, how
// many transcription models are ready, and any running job. These are compact
// pills next to the brand, polled, so the shell header always reflects health.
function mountTopbarStatus() {
  const host = document.getElementById("nd-topbar-status");
  if (!host) return () => {};
  const appPill = statusPill("loading", "app");
  const modePill = statusPill("loading", "mode");
  modePill.id = "topbar-mode-pill";  // hidden off gb10 (GPU-mode is appliance-only)
  const modelsPill = statusPill("idle", "models");
  const jobsPill = statusPill("active", "jobs");
  host.append(appPill, modePill, modelsPill, jobsPill);
  modelsPill.hidden = true;
  jobsPill.hidden = true;  // shown only while a job runs

  async function refresh() {
    try {
      const [d, g] = await Promise.all([
        get("/api/admin/system/status"),
        get("/api/admin/gpu/status").catch(() => ({})),
      ]);
      const labels = { reachable: "App up", down: "App down", warming: "App warming" };
      setPill(appPill, labels[d.main] || d.main || "app ?", d.state || d.main);
      // GPU mode from the live model (/api/admin/gpu/status); coder = normal.
      const gModes = Array.isArray(g.modes) ? g.modes : [];
      const gActive = gModes.find((m) => m.active);
      const modeLabel = gActive ? gActive.label : (g.current || "mode ?");
      setPill(
        modePill,
        g.switching ? `${modeLabel} (switching)` : modeLabel,
        gActive && gActive.name === "coder" ? "ok" : (gActive ? "warn" : "error"),
      );
      const backends = d.backends || {};
      const total = Object.keys(backends).length;
      const ready = Object.values(backends).filter((b) => b && (b.ready || b.status === "active")).length;
      if (total) {
        modelsPill.hidden = false;
        setPill(modelsPill, `${ready}/${total} models`, ready === total ? "ok" : "warn");
      } else {
        modelsPill.hidden = true;
      }
    } catch (e) {
      setPill(appPill, "app ?", "error");
    }
  }
  refresh();
  setInterval(refresh, 30000);
  // The boot() job indicator reuses this pill so the header shows one source.
  return (running) => {
    jobsPill.hidden = !running;
    if (running) setPill(jobsPill, `${running} job${running === 1 ? "" : "s"}`, "active");
  };
}

// Remote support over Cloudflare Zero Trust, rendered for whoever's box this is.
// Disabled = no connector running = nothing to trigger remotely; only a local
// human enables it here, and it is never routed into the tunnel. The console
// knows its own role from /status and shows ONE view (a box is only ever one):
//   - customer box (role != admin): a clean Enable + a big read-aloud PIN.
//   - admin box (role == admin): the fleet dashboard (which boxes are calling
//     in, per-device PIN that yields the exact connect command).
function remoteCard() {
  const pill = statusPill("loading", "...");
  const headline = el("p", { class: "provision-headline" });
  const card = cardSection("remote-card", "Remote support", pill, headline);
  const title = card.querySelector("h4");

  // --- Customer view: enable + the read-aloud PIN -----------------------
  // The PIN is returned once by enable; status never re-emits it (it is stored
  // hashed), so we keep the issued one in memory to display until off/expired.
  let lastPin = null;
  const pinVal = el("div", { class: "remote-pin" });
  const pinBox = el("div", { class: "remote-pin-box", hidden: "" },
    el("div", { class: "remote-pin-cap", text: "Support PIN: read this to your support engineer" }), pinVal);
  const enableBtn = el("button", { class: "btn-primary" }, document.createTextNode("Enable support"));
  const disableBtn = el("button", { class: "btn-ghost" }, document.createTextNode("Turn off"));
  const custActions = el("div", { class: "wan-add-actions", hidden: "" }, enableBtn, disableBtn);

  enableBtn.onclick = async () => {
    if (!(await confirmDialog("Enable remote support?", "A support engineer can connect only after you read them the PIN, and it turns itself off when the time runs out.", { confirmLabel: "Enable support" }))) return;
    enableBtn.disabled = true;
    try {
      const resp = await post("/api/admin/remote/enable", {});
      const r = await resp.json();
      // detail carries the customer-facing reason (not registered / tunnel
      // could not connect); fall back to the error code only without one.
      if (!resp.ok) return alertDialog("Remote support could not start", String(r.detail || r.error || resp.status));
      lastPin = r.pin || null;
      refresh();
    } finally {
      enableBtn.disabled = false;
    }
  };
  disableBtn.onclick = async () => {
    disableBtn.disabled = true;
    try {
      await post("/api/admin/remote/disable", {});
      lastPin = null;
      refresh();
    } finally {
      disableBtn.disabled = false;
    }
  };

  // --- Admin view: fleet device-management dashboard --------------------
  const adminWrap = el("div", { hidden: "" });
  const devices = el("div", { class: "provision-clients-list" });
  // The connect command, rendered as a copyable code block (not a raw dump).
  // Copy uses the shared btn-ghost so the panel has ONE secondary button style.
  const cmdCode = el("code", { class: "remote-cmd-code" });
  const copyBtn = el("button", { class: "btn-ghost remote-copy", type: "button" }, document.createTextNode("Copy"));
  copyBtn.onclick = () => {
    navigator.clipboard?.writeText(cmdCode.textContent);
    copyBtn.textContent = "Copied";
    setTimeout(() => { copyBtn.textContent = "Copy"; }, 1200);
  };
  const cmdNote = el("p", { class: "remote-cmd-note" });
  const cmdOut = el("div", { class: "remote-cmd", hidden: "" },
    el("div", { class: "remote-cmd-row" }, cmdCode, copyBtn), cmdNote);
  adminWrap.append(
    el("p", { class: "remote-hint", text: "A box shows CALLING IN when its operator turns on support. Enter the PIN they read you, then Connect for the exact command." }),
    devices,
    cmdOut,
  );

  async function showConnectCommand(tag, pin) {
    if (!tag) return;
    const resp = await post("/api/admin/remote/connect-command", { tag, pin });
    const r = await resp.json();
    if (!resp.ok) return alertDialog("Action failed", String(r.error || resp.status));
    cmdOut.hidden = false;
    cmdCode.textContent = r.command;
    cmdNote.textContent = r.pin
      ? `Run this on the admin box, then enter PIN ${r.pin} when the box prompts.`
      : "Run this on the admin box, then enter the PIN the operator read you when the box prompts.";
  }

  // One row per registered box (queried from Cloudflare), each with a PIN field
  // ready. A box shows "calling in" once its operator turns support on; Connect
  // is enabled only then (you cannot reach a box that is not calling in).
  // Diagnostic text for an empty device list: distinguish a config gap (no/bad
  // Cloudflare creds on this console) from a genuinely-empty registry, so the
  // operator can tell WHY it is blank instead of guessing.
  const DEVICE_ERRORS = {
    no_credentials: "Cloudflare credentials are not configured on this console, so it can't list enrolled boxes. Run `sddc gb10 admin install` on the admin box (it materializes the creds).",
    cf_client_unavailable: "The Cloudflare client could not be loaded on this console.",
  };
  function deviceErrorText(error) {
    if (DEVICE_ERRORS[error]) return DEVICE_ERRORS[error];
    if (error && error.startsWith("cf_error")) return `Cloudflare API error: ${error.slice(9).trim()}`;
    return "No devices registered yet. A box appears here after it runs bootstrap and enrolls.";
  }

  function renderDevices(list, error) {
    devices.textContent = "";
    if (!list || !list.length) {
      devices.append(el("div", { class: "provision-clients-empty", text: deviceErrorText(error) }));
      return;
    }
    for (const b of list) {
      const callingIn = !!b.calling_in;
      const row = el("div", { class: callingIn ? "remote-device" : "remote-device is-off" },
        el("div", { class: "remote-device-main" },
          el("span", { class: "remote-device-id", text: b.tag }),
          el("span", { class: "remote-device-host", text: b.hostname || "" })),
        statusPill(callingIn ? "active" : "off", callingIn ? "calling in" : "support off"));
      // Connect controls only when the box is calling in (you cannot reach a box
      // whose operator has not turned support on). Offline rows are status-only.
      if (callingIn) {
        const pinInput = el("input", { class: "remote-pin-input", type: "text",
          placeholder: "PIN", maxlength: "6", inputmode: "numeric" });
        const go = el("button", { class: "btn-primary" }, document.createTextNode("Connect"));
        go.onclick = () => showConnectCommand(b.tag, pinInput.value.trim());
        row.append(el("div", { class: "remote-device-actions" }, pinInput, go));
      }
      devices.append(row);
    }
  }

  async function refresh() {
    try {
      const d = await get("/api/admin/remote/status");
      const s = d.support || {};
      if (d.role === "admin") {
        title.textContent = "Remote device management";
        card.classList.add("is-admin");  // the device table spans the full grid row
        adminWrap.hidden = false;
        custActions.hidden = true;
        pinBox.hidden = true;
        const list = Array.isArray(d.devices) ? d.devices : [];
        const calling = list.filter((x) => x.calling_in).length;
        const err = d.devices_error;
        setPill(pill, err ? "warn" : (calling ? "active" : "ok"),
          err ? "needs setup" : (calling ? `${calling} calling in` : "ready"));
        headline.textContent = "Enrolled support boxes across the fleet.";
        renderDevices(list, err);
        return;
      }
      // customer box: enable + read-aloud PIN
      card.classList.remove("is-admin");
      title.textContent = "Remote support";
      adminWrap.hidden = true;
      custActions.hidden = false;
      if (s.active) {
        setPill(pill, "active", "on");
        const mins = Math.round((s.expires_in_s || 0) / 60);
        enableBtn.hidden = true;
        disableBtn.hidden = false;
        pinBox.hidden = false;
        if (lastPin) {
          pinVal.textContent = lastPin;
          headline.textContent = `Support is ON. It turns off by itself in about ${mins} min.`;
        } else {
          pinVal.textContent = "------";
          headline.textContent = `Support is ON (about ${mins} min left). To see a fresh PIN, turn it off and on again.`;
        }
      } else {
        setPill(pill, "off", "off");
        enableBtn.hidden = false;
        disableBtn.hidden = true;
        pinBox.hidden = true;
        headline.textContent = "Off. Turn this on only when you want a support engineer to connect to this box.";
      }
    } catch (e) {
      setPill(pill, "error", "error");
      headline.textContent = "(could not read remote-support state)";
    }
  }

  card.append(custActions, pinBox, adminWrap);
  refresh();
  setInterval(refresh, 15000);
  return card;
}

// A NON-FUNCTIONAL preview of the customer-box remote-support view, shown on the
// admin console so an operator can see exactly what a client sees. It toggles a
// sample PIN locally and never calls the API (real enable/disable lives on the
// customer box; the admin box's own support stack is not touched here).
function remoteClientCard() {
  const pill = statusPill("off", "off");
  const headline = el("p", { class: "provision-headline" });
  const card = cardSection("remote-client-card", "Remote support", pill, headline);
  const pinVal = el("div", { class: "remote-pin" });
  const pinBox = el("div", { class: "remote-pin-box", hidden: "" },
    el("div", { class: "remote-pin-cap", text: "Support PIN: read this to your support engineer" }), pinVal);
  const enableBtn = el("button", { class: "btn-primary" }, document.createTextNode("Enable support"));
  const disableBtn = el("button", { class: "btn-ghost" }, document.createTextNode("Turn off"));
  const actions = el("div", { class: "wan-add-actions" }, enableBtn, disableBtn);
  const note = el("p", { class: "remote-hint", text: "Preview of the customer view (this box is the admin). Enabling here is a no-op." });
  function setOn(on) {
    setPill(pill, on ? "on" : "off", on ? "active" : "off");
    pinBox.hidden = !on;
    enableBtn.hidden = on;
    disableBtn.hidden = !on;
    if (on) pinVal.textContent = "472913";
    headline.textContent = on
      ? "Support is ON. It turns off by itself in about 60 min."
      : "Off. Turn this on only when you want a support engineer to connect to this box.";
  }
  enableBtn.onclick = () => setOn(true);
  disableBtn.onclick = () => setOn(false);
  card.append(actions, pinBox, note);
  setOn(false);
  return card;
}

// The WARP egress control lives in the WAN card: a wgcf section driven by the
// net daemon through the /api/admin/warp/* console proxy (status/up/down/
// license). There is no native WARP card; the old "WARP egress (Zero Trust)"
// warp-cli card was removed with the Zero Trust client.

// k3s topology card: the full cluster picture (nodes, workloads grouped by
// namespace, services, Helm releases) plus the enable/disable/deploy actions.
// Reads /api/admin/k3s/topology; actions run as durable jobs like any control
// card. Full-width via #k3s-card in console.css.

const K3S_SYSTEM_NS = new Set(["kube-system", "kube-public", "kube-node-lease"]);

function k3sStat(value, label, tone) {
  const stat = el("div", { class: "k3s-stat" },
    el("span", { class: "k3s-stat-value", text: String(value) }),
    el("span", { class: "k3s-stat-label", text: label }));
  if (tone) stat.setAttribute("data-tone", tone);
  return stat;
}

function k3sBlock(title, meta) {
  const h = el("h5", { class: "k3s-block-title" }, document.createTextNode(title));
  if (meta) h.append(el("span", { class: "k3s-block-meta", text: meta }));
  return el("div", { class: "k3s-block" }, h);
}

function k3sBadge(text, tone) {
  const b = el("span", { class: "k3s-badge", text });
  if (tone) b.setAttribute("data-tone", tone);
  return b;
}

// Pod health -> dot state. A Succeeded pod is a finished Job (neutral), not a
// fault; a Running-but-not-ready or Failed pod is an error; Pending is a warn.
function podDotState(p) {
  if (p.ready) return "ok";
  if (p.phase === "Succeeded") return "none";
  if (p.phase === "Pending") return "warn";
  return "error";
}

function k3sPodRow(p) {
  const dot = el("span", { class: "k3s-dot", "data-state": podDotState(p) });
  const badges = el("div", { class: "k3s-pod-badges" });
  if (p.phase === "Succeeded") {
    badges.append(k3sBadge("done", null));
  } else {
    const readyTone = p.ready ? "ok" : (p.phase === "Pending" ? "warn" : "error");
    badges.append(k3sBadge(`${p.ready_containers}/${p.total_containers}`, readyTone));
  }
  if (p.restarts > 0) badges.append(k3sBadge(`${p.restarts}x`, p.restarts >= 5 ? "error" : "warn"));
  if (p.gpu) badges.append(k3sBadge("GPU", "gpu"));
  return el("li", { class: "k3s-pod" },
    dot,
    el("span", { class: "k3s-pod-name", text: p.name, title: p.name }),
    badges);
}

function k3sNodeCard(n) {
  const dot = el("span", { class: "k3s-dot", "data-state": n.ready ? "ok" : "error" });
  const gpu = n.gpu_capacity ? `  -  ${n.gpu_capacity} GPU` : "";
  return el("div", { class: "k3s-node" },
    el("div", { class: "k3s-node-head" },
      dot,
      el("span", { class: "k3s-node-name", text: n.name, title: n.name }),
      el("span", { class: "k3s-node-roles", text: (n.roles || []).join(" ") })),
    el("p", { class: "k3s-node-line", text: `${n.version}  -  ${n.internal_ip}` }),
    el("p", { class: "k3s-node-line", text: `${n.cpu} cpu  -  ${n.memory}${gpu}` }),
    el("p", { class: "k3s-node-line", text: n.os }));
}

function renderK3sBody(body, d) {
  body.innerHTML = "";
  const t = d.totals || {};
  const gpu = d.gpu || {};
  const stats = el("div", { class: "k3s-stats" });
  stats.append(
    k3sStat(`${t.nodes_ready || 0}/${t.nodes || 0}`, "nodes ready",
      (t.nodes_ready === t.nodes) ? "ok" : "warn"),
    k3sStat(`${t.pods_ready || 0}/${t.pods || 0}`, "pods ready", null),
  );
  if (t.pods_problem) stats.append(k3sStat(t.pods_problem, "problems", "error"));
  if (t.pods_done) stats.append(k3sStat(t.pods_done, "completed", null));
  stats.append(
    k3sStat((d.services || []).length, "services", null),
    k3sStat((d.helm || []).length, "helm", null),
  );
  if (gpu.capacity || gpu.in_use) stats.append(k3sStat(`${gpu.in_use}`, "gpu in use", "ok"));
  body.append(stats);

  // The blocks (nodes, workloads, services, helm) flow into columns when the
  // card is wide, so a wide ultrawide window does not leave sparse rows.
  const cols = el("div", { class: "k3s-columns" });

  // Nodes.
  const nodes = d.nodes || [];
  const nodeBlock = k3sBlock("Nodes", `${nodes.length}`);
  const nodeGrid = el("div", { class: "k3s-nodes" });
  nodes.forEach((n) => nodeGrid.append(k3sNodeCard(n)));
  if (!nodes.length) nodeGrid.append(el("p", { class: "k3s-empty", text: "no nodes" }));
  nodeBlock.append(nodeGrid);
  cols.append(nodeBlock);

  // Workloads, grouped by namespace (application namespaces first).
  const nsMap = d.namespaces || {};
  const names = Object.keys(nsMap);
  const appNs = names.filter((n) => !K3S_SYSTEM_NS.has(n)).sort();
  const sysNs = names.filter((n) => K3S_SYSTEM_NS.has(n)).sort();
  const wlBlock = k3sBlock("Workloads", `${t.pods || 0} pods`);
  if (!names.length) wlBlock.append(el("p", { class: "k3s-empty", text: "no pods" }));
  for (const ns of [...appNs, ...sysNs]) {
    const pods = nsMap[ns] || [];
    const group = el("div", { class: K3S_SYSTEM_NS.has(ns) ? "k3s-ns k3s-ns-system" : "k3s-ns" },
      el("div", { class: "k3s-ns-head" },
        el("span", { class: "k3s-ns-name", text: ns }),
        el("span", { class: "k3s-ns-count", text: `${pods.length} pod${pods.length === 1 ? "" : "s"}` })));
    const ul = el("ul", { class: "k3s-pods" });
    pods.forEach((p) => ul.append(k3sPodRow(p)));
    group.append(ul);
    wlBlock.append(group);
  }
  cols.append(wlBlock);

  // Services.
  const services = d.services || [];
  const svcBlock = k3sBlock("Services", `${services.length}`);
  const svcList = el("ul", { class: "k3s-rows" });
  if (!services.length) svcList.append(el("li", { class: "k3s-empty", text: "no services" }));
  for (const s of services) {
    svcList.append(el("li", { class: "k3s-row" },
      el("span", { class: "k3s-row-name", text: `${s.namespace}/${s.name}`, title: `${s.namespace}/${s.name}` }),
      el("span", { class: "k3s-row-ports", text: (s.ports || []).join(" ") || "-" }),
      el("span", { class: "k3s-row-meta", text: `${s.type}  ${s.cluster_ip}` })));
  }
  svcBlock.append(svcList);
  cols.append(svcBlock);

  // Helm releases.
  const helm = d.helm || [];
  const helmBlock = k3sBlock("Helm releases", `${helm.length}`);
  const helmList = el("ul", { class: "k3s-rows" });
  if (!helm.length) helmList.append(el("li", { class: "k3s-empty", text: "no releases" }));
  for (const h of helm) {
    helmList.append(el("li", { class: "k3s-row" },
      el("span", { class: "k3s-row-name", text: `${h.namespace}/${h.name}` }),
      statusPill(pillState(h.status === "deployed" ? "ok" : h.status), h.status),
      el("span", { class: "k3s-row-meta", text: `${h.chart}  rev ${h.revision}` })));
  }
  helmBlock.append(helmList);
  cols.append(helmBlock);

  body.append(cols);
}

function k3sCard() {
  const pill = statusPill("loading", "...");
  const headline = el("p", { class: "provision-headline" });
  const card = cardSection("k3s-card", "k3s cluster", pill, headline);
  const body = el("div", {});
  const log = el("pre", { class: "provision-events-log", hidden: "" });
  card.append(body);

  async function refresh() {
    try {
      const d = await get("/api/admin/k3s/topology");
      setPill(pill, d.state || "unknown", d.state);
      headline.textContent = d.summary || "";
      renderK3sBody(body, d);
    } catch (e) {
      setPill(pill, "error", "error");
      headline.textContent = "(cluster topology unavailable)";
    }
  }

  // enable/disable/deploy run as durable jobs (single-flighted with all mutations).
  const actions = { enable: false, disable: true, deploy: true };
  const row = el("div", { class: "wan-add-actions" });
  for (const [act, danger] of Object.entries(actions)) {
    const b = el("button", { class: danger ? "btn-ghost" : "btn-primary" }, document.createTextNode(act));
    b.onclick = async () => {
      if (danger && !(await confirmDialog("k3s", `${act}? This changes appliance state.`, { confirmLabel: act, destructive: true }))) return;
      b.disabled = true;
      try {
        const resp = await post(`/api/admin/k3s/${act}`, danger ? { confirm: true } : {});
        const r = await resp.json();
        if (resp.status === 409) return alertDialog("Busy", `A mutating job is running (${r.running_job}).`);
        if (!resp.ok) return alertDialog("Action failed", String(r.error || resp.status));
        log.hidden = false;
        log.textContent = "";
        await followJob(r.job_id, log, pill);
        refresh();
      } finally {
        b.disabled = false;
      }
    };
    row.append(b);
  }
  card.append(row, log);
  refresh();
  reattachRunning("k3s", log, pill);
  setInterval(refresh, 15000);
  return card;
}

// Report this browser's screen + viewport to the server, which logs it. The
// console is reached from an unknown machine, so this is how the layout gets
// tuned to the resolution actually in use. Fire on load and on resize (debounced).
function reportClientMetrics() {
  const m = {
    screen_w: screen.width, screen_h: screen.height,
    inner_w: window.innerWidth, inner_h: window.innerHeight,
    dpr: window.devicePixelRatio, ua: navigator.userAgent,
  };
  post("/api/admin/client-metrics", m).catch(() => {});
}

function watchClientMetrics() {
  reportClientMetrics();
  let timer = null;
  window.addEventListener("resize", () => {
    clearTimeout(timer);
    timer = setTimeout(reportClientMetrics, 500);
  });
}

// boot.

function boot() {
  document.getElementById("wiki-link").href = `http://${location.hostname}:4321/`;
  const mainLink = document.getElementById("main-app-link");
  if (mainLink) mainLink.href = `https://${location.hostname}/`;
  document.getElementById("signout").onclick = async () => {
    await post("/api/admin/logout", {});
    location.reload();
  };
  watchClientMetrics();

  // System status (app up, GPU mode, models ready) and live job activity live in
  // the TOPBAR, so the shell header always reflects health and there is no
  // redundant status card. mountTopbarStatus returns the job-indicator setter.
  const setJobs = mountTopbarStatus();
  pollTopbarJobs(setJobs);

  // One uniform responsive grid for every card. The network + provision
  // skeletons stay where shell.html put them (direct children of main.nd-main,
  // so they are grid items already); the native cards append into #cards
  // (display:contents) so they join the same grid. Visual priority + the few
  // wider cards (network, k3s, provision) are set by CSS `order` / `grid-column`
  // in console.css, not by DOM order, so every short card is the same width.
  // The Updates & health card self-mounts from admin-updates-card.js.
  const cardsHost = document.getElementById("cards");
  cardsHost.append(
    remoteClientCard(),
    remoteCard(),
    k3sCard(),
    controlCard("host", "Host firmware + packages",
      ["firmware-apply", "apt-ensure"], ["firmware-apply", "apt-ensure"],
      "Firmware, driver, and apt-package baseline for this appliance."),
  );

  // "Provision a fresh GB10" stands up a NEW blank bare-metal box: an
  // installer/fleet-admin job, not something a customer does. Show it only on an
  // admin box (same role signal the remote card uses); hide it on customer
  // appliances. Hidden by default until the role check confirms admin.
  // Provision (new-box installer) and the customer-view PREVIEW are admin-only:
  // a customer box renders its real remote-support card, not a preview of it.
  const provision = document.getElementById("provision-card");
  const clientPreview = document.getElementById("remote-client-card");
  for (const elx of [provision, clientPreview]) {
    if (elx) elx.hidden = true;
  }
  get("/api/admin/remote/status")
    .then((d) => {
      if (d && d.role === "admin") {
        if (provision) provision.hidden = false;
        if (clientPreview) clientPreview.hidden = false;
      }
    })
    .catch(() => {});

  // Host-aware cards: off the gb10 appliance the hardware-only controls (remote
  // support, host firmware/apt, WAN, provisioning, GPU-mode) have no backing
  // capability and their routes 403 server-side (host_gate), so hide them here.
  // Presentation only; the server is the authority. k3s / system / jobs stay.
  // On linux-server /api/admin/remote/status itself 403s, so the reveal above
  // never fires: the two paths agree, they do not fight.
  const gb10OnlyCards = ["remote-card", "remote-client-card", "host-card", "wan-card", "provision-card"];
  get("/api/admin/host-profile")
    .then((h) => {
      if (h && h.is_gb10) return;
      for (const id of gb10OnlyCards) {
        const el = document.getElementById(id);
        if (el) el.hidden = true;
      }
      const modePill = document.getElementById("topbar-mode-pill");
      if (modePill) modePill.hidden = true;
    })
    .catch(() => {});
}

boot();
