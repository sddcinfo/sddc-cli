// Mode panel: THE one mode surface on :4443. Replaces the old GPU-mode card
// AND the separate Splat field capture card, which described the same
// one-GPU-mode reality in two places.
//
// Full top row, split 50/50: LEFT lists every mode from `sddc k3s mode --json`
// (switch / reapply / not-deployed per row, plus Repair and the shared job
// log); RIGHT shows the ACTIVE mode's detail (splat: the field surface;
// coder/dedicated: Meeting Scribe app state; aidp: the console link; imagegen:
// SwarmUI status). A tri-state coherence check runs every refresh regardless
// of mode: incoherent radio/mode/AP state renders a warning with recovery
// controls, never a silently "idle" panel. The panel also owns the header
// #app-link (label + href + hidden set atomically per refresh).
//
// Loaded AFTER app.js so it reuses the shared helpers (el / cardSection /
// statusPill / setPill / get / post / followJob / reattachRunning /
// confirmDialog / alertDialog) and mounts into #cards.
"use strict";

(function () {
  function row(label, valueNode) {
    return el("li", {}, el("span", { text: label }), valueNode);
  }

  function modePanel() {
    const pill = statusPill("loading", "...");
    const headline = el("p", { class: "provision-headline" });
    const card = cardSection("gpu-card", "GPU mode", pill, headline);
    const titleEl = card.querySelector("h4");

    const split = el("div", { class: "mode-split" });
    const listPane = el("div", { class: "mode-list" });
    const detailPane = el("div", { class: "mode-detail" });
    split.append(listPane, detailPane);
    const log = el("pre", { class: "provision-events-log", hidden: "" });
    card.append(split, log);

    // One response handler for every mutation this panel can fire. Busy and
    // precondition_failed are BOTH 409s but mean different things: the old
    // splat card rendered a precondition refusal as "Busy ... undefined".
    async function handleAction(resp) {
      const r = await resp.json().catch(() => ({}));
      if (resp.status === 409 && r.error === "precondition_failed") {
        alertDialog("Not allowed right now", String(r.detail || "precondition failed"));
        return;
      }
      if (resp.status === 409) {
        alertDialog("Busy", `A mutating job is already running (${r.running_job || "?"}).`);
        return;
      }
      if (!resp.ok) {
        alertDialog("Action failed", String(r.error || resp.status));
        return;
      }
      log.hidden = false;
      log.textContent = "";
      await followJob(r.job_id, log, pill);
      refresh();
    }

    function btn(label, primary, onclick) {
      const b = el("button", { class: primary ? "btn-primary" : "btn-ghost" }, document.createTextNode(label));
      b.onclick = async () => { b.disabled = true; try { await onclick(); } finally { b.disabled = false; } };
      return b;
    }

    async function switchMode(name, label, reapply) {
      const message = reapply
        ? `Reapply ${label}? Re-runs the mode activation (idempotent): restores the radio handoff and parks anything stray.`
        : `Switch the GPU to ${label}? This pauses the other GPU work for a few minutes.`;
      if (!(await confirmDialog("Confirm", message, { confirmLabel: reapply ? "Reapply" : label, destructive: true }))) return;
      await handleAction(await post("/api/admin/gpu/mode", { name, confirm: true }));
    }

    async function splatAction(action, title, message) {
      if (!(await confirmDialog(title, message, { confirmLabel: title, destructive: true }))) return;
      await handleAction(await post(`/api/admin/splat/${action}`, { confirm: true }));
    }

    // ── Left pane: the switcher ─────────────────────────────────
    function renderList(model) {
      listPane.textContent = "";
      const rows = el("ul", { class: "system-backends" });
      let primary = true;
      for (const m of model.modes || []) {
        const text = el("div", { class: "mode-row-text" },
          el("span", { class: "mode-row-label", text: m.label }),
          el("span", { class: "mode-row-desc", text: m.description }));
        const action = el("div", { class: "mode-row-action" });
        if (m.active) {
          action.append(statusPill("ok", "active"));
          const re = btn("Reapply", false, () => switchMode(m.name, m.label, true));
          re.disabled = !!model.switching;
          action.append(re);
        } else if (m.deployed === false) {
          // Not switchable: posting an undeployed mode only mints a job that
          // fails later in the CLI.
          action.append(statusPill("none", "not deployed"));
        } else {
          const b = btn("Switch", primary, () => switchMode(m.name, m.label, false));
          b.disabled = !!model.switching;
          primary = false;
          action.append(b);
        }
        rows.append(el("li", { class: "mode-row" }, text, action));
      }
      listPane.append(rows);
      if (model.switching) {
        listPane.append(el("p", { class: "remote-hint", text: "Switching GPU mode now (this takes a few minutes)." }));
      }
      const actions = el("div", { class: "wan-add-actions" });
      const repair = btn("Repair", false, async () => handleAction(await post("/api/admin/gpu/repair", {})));
      repair.disabled = !!model.switching;
      actions.append(repair);
      listPane.append(actions);
    }

    // ── Coherence (tri-state; unknown is never coerced coherent) ─
    function signals(splatD, radio) {
      const modeState = splatD && splatD.mode && typeof splatD.mode.splat_active === "boolean"
        ? (splatD.mode.splat_active ? "splat" : "other")
        : "unknown";
      return {
        modeState,
        owner: radio ? radio.owner : null,
        fieldApUp: !!(splatD && splatD.ap && splatD.ap.state === "activated"),
        rollupBad: !!(splatD && (splatD.state === "warn" || splatD.state === "error")),
      };
    }

    function coherence(sig) {
      if (sig.modeState === "unknown") return "unknown";
      const ownerSplat = sig.owner === null ? sig.modeState === "splat" : sig.owner === "splat";
      if (sig.modeState === "splat" && ownerSplat) return sig.rollupBad ? "degraded" : "splat";
      if (sig.modeState === "other" && !ownerSplat && !sig.fieldApUp && !sig.rollupBad) return "idle";
      return "mismatch";
    }

    function mismatchDetail(sig, kind) {
      if (kind === "unknown") return "splat field status is unreadable; state unknown";
      const parts = [];
      if (sig.owner !== null && (sig.owner === "splat") !== (sig.modeState === "splat")) {
        parts.push(`radio owner is ${sig.owner} but GPU mode is ${sig.modeState === "splat" ? "splat" : "not splat"}`);
      }
      if (sig.modeState !== "splat" && sig.fieldApUp) parts.push("field AP still up outside splat mode");
      if (sig.rollupBad) parts.push("field status reports a problem");
      return parts.join("; ") || "state mismatch";
    }

    // Recovery controls chosen per mismatch: AP down only when the server
    // would allow it (splat owns the radio OR the field AP is genuinely up);
    // the Reapply button on the active row is the general reconciler.
    function recoveryBlock(sig, kind) {
      const box = el("div", {});
      box.append(row("Warning", statusPill("warn", mismatchDetail(sig, kind))));
      const actions = el("div", { class: "wan-add-actions" });
      if (sig.owner === "splat" || sig.fieldApUp) {
        actions.append(btn("AP down", false, () => splatAction("ap-down", "AP down",
          "Deactivates the splatfarm-field AP (does not restore the scribe AP; use Reapply for a full reconcile).")));
      }
      box.append(actions);
      box.append(el("p", { class: "remote-hint", text: "Reapply the active mode (left) to fully reconcile the radio and services." }));
      return box;
    }

    // ── Right pane: active-mode detail ──────────────────────────
    function hotspotRow(radio) {
      const ssid = (radio && radio.scribe_ssid) || "Dell Meeting";
      return row("Wi-Fi hotspot", el("span", { text: ssid }));
    }

    function openRow(label, href) {
      return row(label, el("a", { href, target: "_blank", rel: "noopener", text: "open" }));
    }

    function renderSplatDetail(list, splatD) {
      const ap = (splatD && splatD.ap) || {};
      if (ap.managed) {
        const apTxt = `${ap.ssid || "?"} · ${ap.band || "?"}/${ap.channel || "?"} · ${ap.security || "?"}`;
        list.append(row(apTxt, statusPill(ap.state === "activated" ? "ok" : "warn", ap.state || "?")));
        list.append(row("AP clients", el("span", { text: String((ap.clients || []).length) })));
      } else {
        list.append(row("AP", statusPill("none", "not on this box")));
      }
      const pod = (splatD && splatD.pod) || {};
      list.append(row("Pod", statusPill(pod.running ? "ok" : "warn", pod.running ? "running" : "stopped")));
      const mdns = (splatD && splatD.mdns) || {};
      list.append(row("Discovery (mDNS)", statusPill(mdns.unit_active ? "ok" : "warn", mdns.unit_active ? "advertising" : "off")));
      const fp = mdns.fingerprint;
      list.append(row("Coordinator fp", el("span", { text: fp ? `${fp.slice(0, 16)}…` : "n/a" })));
      const viewer = (splatD && splatD.viewer && splatD.viewer.url) || null;
      if (viewer) list.append(openRow("Viewer", viewer));
      const actions = el("div", { class: "wan-add-actions" });
      actions.append(btn("AP up", false, () => splatAction("ap-up", "AP up",
        "Takes the meeting-scribe AP down (single radio) and brings splatfarm-field up.")));
      actions.append(btn("AP down", false, () => splatAction("ap-down", "AP down",
        "Deactivates splatfarm-field (does not restore the scribe AP).")));
      actions.append(btn("Restore transcription", false, () => splatAction("mode-scribe", "Restore",
        "Switches back to meeting-scribe: stops the splat pod + field AP and restores the DellDemo-AP hotspot.")));
      return actions;
    }

    function renderDetail(model, splatD, radio, system, imagegen) {
      detailPane.textContent = "";
      const active = (model.modes || []).find((m) => m.active);
      const current = model.current;
      detailPane.append(el("p", { class: "mode-detail-title", text: active ? active.label : "Current mode" }));
      if (active) detailPane.append(el("p", { class: "remote-hint", text: active.description }));
      const list = el("ul", { class: "system-backends" });
      let tailActions = null;

      const sig = signals(splatD, radio);
      const kind = coherence(sig);

      if (current === "splat") {
        if (kind === "degraded" || kind === "mismatch" || kind === "unknown") {
          list.append(row("Warning", statusPill("warn", mismatchDetail(sig, kind))));
        }
        tailActions = renderSplatDetail(list, splatD);
      } else {
        if (current === "coder" || current === "dedicated") {
          if (system) {
            list.append(row("Meeting Scribe app",
              statusPill(system.state === "ok" ? "ok" : (system.state === "warn" ? "warn" : "error"),
                system.main || system.state || "?")));
            if (system.detail) list.append(row("Detail", el("span", { text: String(system.detail).slice(0, 120) })));
          }
          list.append(hotspotRow(radio));
          list.append(openRow("Open Meeting Scribe", `https://${location.hostname}/`));
        } else if (current === "aidp") {
          if (system && system.state === "ok") {
            list.append(row("Console", statusPill("ok", "reachable")));
          }
          list.append(hotspotRow(radio));
          list.append(openRow("Open AI Data Platform console", `https://${location.hostname}/`));
        } else if (current === "imagegen") {
          if (imagegen) {
            list.append(row("SwarmUI", statusPill(imagegen.state === "ok" ? "ok" : "warn",
              imagegen.state || "?")));
            if (imagegen.text) list.append(row("Detail", el("span", { text: String(imagegen.text).slice(0, 120) })));
          }
          list.append(hotspotRow(radio));
        }
        if (kind === "mismatch" || kind === "unknown") {
          detailPane.append(recoveryBlock(sig, kind));
        }
      }
      detailPane.append(list);
      if (tailActions) detailPane.append(tailActions);
    }

    // ── Header app link: label + href + hidden set TOGETHER ─────
    function updateAppLink(model, splatD) {
      const link = document.getElementById("app-link");
      if (!link) return;
      let label = null;
      let href = null;
      if (model && !model.switching) {
        const host = location.hostname;
        if (model.current === "coder" || model.current === "dedicated") {
          label = "Meeting Scribe";
          href = `https://${host}/`;
        } else if (model.current === "aidp") {
          label = "AI Data Platform";
          href = `https://${host}/`;
        } else if (model.current === "splat") {
          const url = splatD && splatD.viewer && splatD.viewer.url;
          if (url) { label = "Splat viewer"; href = url; }
        }
        // imagegen: SwarmUI is ClusterIP-only, nothing browser-reachable.
      }
      if (!label || !href) {
        link.hidden = true;
        link.removeAttribute("href");
        link.textContent = "";
        return;
      }
      link.textContent = `${label} →`;
      link.href = href;
      link.hidden = false;
    }

    async function refresh() {
      let model = null;
      try {
        model = await get("/api/admin/gpu/status");
      } catch (e) {
        titleEl.textContent = "GPU mode";
        setPill(pill, "error", "error");
        headline.textContent = "Could not read the GPU state.";
        updateAppLink(null, null);
        return;
      }
      const [splatD, radio] = await Promise.all([
        get("/api/admin/splat/status").catch(() => null),
        get("/api/admin/radio").catch(() => null),
      ]);
      let system = null;
      if (["coder", "dedicated", "aidp"].includes(model.current)) {
        system = await get("/api/admin/system/status").catch(() => null);
      }
      let imagegen = null;
      if (model.current === "imagegen") {
        imagegen = await get("/api/admin/imagegen/status").catch(() => null);
      }

      const active = (model.modes || []).find((m) => m.active);
      titleEl.textContent = "GPU mode";
      setPill(pill, model.switching ? "switching" : (active ? active.label : "unknown"),
        model.switching ? "active" : (active ? (active.name === "coder" ? "ok" : "warn") : "error"));
      headline.textContent = model.switching
        ? "Switching GPU mode now (this takes a few minutes)."
        : "One heavy GPU consumer at a time; the right side describes what this box is serving now.";
      renderList(model);
      renderDetail(model, splatD, radio, system, imagegen);
      updateAppLink(model, splatD);
    }

    refresh();
    reattachRunning("gpu", log, pill);
    // Bare namespace prefix: matches splat:mode-splat, splat:ap-up, ... (the
    // old card passed "splat:mode-splat", which the helper turned into the
    // never-matching "splat:mode-splat:").
    reattachRunning("splat", log, pill);
    setInterval(refresh, 15000);
    return card;
  }

  const host = document.getElementById("cards");
  if (host) host.append(modePanel());
})();
