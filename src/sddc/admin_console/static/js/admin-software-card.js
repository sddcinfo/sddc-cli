// Software card: the single "is my software right?" surface. The top shows the
// running release vs the latest PUBLIC release per stack with Update now + Run
// health check; below it the minimum-requirement posture (driver / CUDA / k3s /
// models / ...) with a one-click Remediate per failing component. Update, health
// check, and remediate each run as a durable job streaming into the shared log;
// the header pill reflects the worse of the two sections.
//
// Loaded AFTER app.js so it reuses app.js's shared helpers (el / cardSection /
// statusPill / setPill / get / post / followJob / reattachRunning) and mounts
// into the already-built #cards host; CSS `#software-card { order }` sets its
// grid position. Reuses existing CSS classes only, so the static-class guard
// (which also scans this file) stays green.
"use strict";

(function () {
  const UPDATE_ROW = {
    up_to_date: ["ok", "up to date"],
    behind: ["warn", "update available"],
    drift: ["warn", "drift"],
    unverified: ["warn", "unverified"],
    unknown: ["warn", "unknown"],
    error: ["error", "error"],
  };
  const RANK = { ok: 0, none: 0, warn: 1, unverified: 1, error: 2 };

  function softwareCard() {
    const pill = statusPill("loading", "...");
    const headline = el("p", { class: "provision-headline", text:
      "Release version, updates, health check, and minimum-requirement posture for this appliance." });
    const card = cardSection("software-card", "Software", pill, headline);
    const relList = el("ul", { class: "system-backends" });
    const actions = el("div", { class: "wan-add-actions" });
    const reqLabel = el("p", { class: "remote-hint", text: "Minimum requirements" });
    const reqList = el("ul", { class: "system-backends" });
    const log = el("pre", { class: "provision-events-log", hidden: "" });

    let updState = "ok";
    let reqState = "ok";
    function setCombinedPill() {
      const worst = (RANK[updState] || 0) >= (RANK[reqState] || 0) ? updState : reqState;
      setPill(pill, worst, worst);
    }

    async function runAction(path, body, btn) {
      btn.disabled = true;
      try {
        const resp = await post(path, body);
        const r = await resp.json();
        if (resp.status === 409) return alertDialog("Busy", `A mutating job is running (${r.running_job}).`);
        if (!resp.ok) return alertDialog("Action failed", String(r.error || resp.status));
        log.hidden = false;
        log.textContent = "";
        await followJob(r.job_id, log, pill);
        refreshUpdate();
      } finally {
        btn.disabled = false;
      }
    }
    const updateBtn = el("button", { class: "btn-primary" }, document.createTextNode("Update now"));
    // Only "behind"/"drift" mean there is actually something to pull. When the
    // appliance is up to date (or status is unknown), clicking does nothing but
    // say so, instead of kicking off a pointless multi-minute redeploy.
    const updateAvailable = () => updState === "behind" || updState === "drift";
    updateBtn.onclick = async () => {
      if (!updateAvailable()) return alertDialog("Up to date", "Already on the latest release - nothing to update.");
      if (!(await confirmDialog("Update the appliance?", "Update to the latest public release now? This syncs the release, redeploys the stacks, and re-validates (a few minutes).", { confirmLabel: "Update now" }))) return;
      runAction("/api/admin/update/start", { confirm: true }, updateBtn);
    };
    const healthBtn = el("button", { class: "btn-ghost" }, document.createTextNode("Run health check"));
    healthBtn.onclick = () => runAction("/api/admin/update/healthcheck", {}, healthBtn);
    actions.append(updateBtn, healthBtn);

    async function remediate(slug, btn) {
      if (!(await confirmDialog("Remediate", `Remediate ${slug}? This changes appliance state.`, { confirmLabel: "Remediate", destructive: true }))) return;
      btn.disabled = true;
      try {
        const resp = await post("/api/admin/versions/remediate", { component: slug });
        const r = await resp.json();
        if (resp.status === 409) return alertDialog("Busy", `A mutating job is running (${r.running_job}).`);
        if (!resp.ok) return alertDialog("Action failed", String(r.error || resp.status));
        log.hidden = false;
        log.textContent = "";
        await followJob(r.job_id, log, pill);
        refreshReq();
      } finally {
        btn.disabled = false;
      }
    }

    async function refreshUpdate() {
      let d;
      try {
        d = await get("/api/admin/update/status");
      } catch (e) {
        updState = "error";
        return setCombinedPill();
      }
      updState = d.state || "unknown";
      relList.innerHTML = "";
      for (const [name, c] of Object.entries(d.by_component || d.by_stack || {})) {
        const [pstate, plabel] = UPDATE_ROW[c.state] || ["unknown", c.state || "unknown"];
        const running = c.running || c.checkout || "?";
        const detail = c.state === "up_to_date" ? `${running} (latest)` : `${running} -> ${c.latest || "?"}`;
        relList.append(el("li", {}, el("span", { text: `${name}: ${detail}` }), statusPill(pstate, plabel)));
      }
      if (d.sddc_cli) {
        relList.append(el("li", {}, el("span", { text: `sddc-cli: ${d.sddc_cli}` }), statusPill("none", "managed")));
      }
      // The status pill + release list already show up-to-date; keep the button
      // visually identical to every other card's primary (no greyed/disabled
      // state). "Nothing to update" is handled as a no-op on click instead.
      setCombinedPill();
    }

    async function refreshReq() {
      let d;
      try {
        d = await get("/api/admin/versions/status");
      } catch (e) {
        reqState = "error";
        reqList.innerHTML = "";
        return setCombinedPill();
      }
      reqState = d.state || "unknown";
      reqList.innerHTML = "";
      for (const [slug, c] of Object.entries(d.by_component || {})) {
        const li = el("li", {},
          el("span", { text: `${slug}: ${(c.actual || "").slice(0, 80)}` }),
          statusPill(c.ok ? "ok" : "error", c.ok ? "ok" : "needs fix"));
        if (!c.ok && c.remediable) {
          const b = el("button", { class: "btn-ghost" }, document.createTextNode("Remediate"));
          b.onclick = () => remediate(slug, b);
          li.append(b);
        }
        reqList.append(li);
      }
      setCombinedPill();
    }

    card.append(relList, actions, reqLabel, reqList, log);
    refreshUpdate();
    refreshReq();
    reattachRunning("update", log, pill);
    reattachRunning("healthcheck", log, pill);
    reattachRunning("remediate", log, pill);
    setInterval(refreshUpdate, 300000);
    setInterval(refreshReq, 30000);
    return card;
  }

  const host = document.getElementById("cards");
  if (host) host.append(softwareCard());
})();
