// Styled confirm/alert dialogs that replace the native window.confirm/alert.
//
// Built on the native <dialog> element + showModal(), which gives us, for free:
// a top-layer render (above every card, no z-index juggling), a focus trap, an
// inert background, focus restore to the trigger on close, and Esc-to-cancel.
// We add backdrop-click-to-cancel and a slide-in animation; "Enter = confirm"
// falls out of autofocusing the primary button (native button activation), so a
// user who tabs to Cancel still gets Enter = Cancel.
//
// SECURITY: title/message are inserted with textContent ONLY, never innerHTML.
// Several callers pass attacker-influenced strings (nearby Wi-Fi SSIDs, route
// error text); the old window.alert/confirm were text-only and this must stay so,
// or a crafted SSID like `<img src=x onerror=...>` would inject script into the
// authenticated console.
"use strict";

(function () {
  let seq = 0;

  function showDialog(opts) {
    return new Promise((resolve) => {
      const titleId = "modal-title-" + ++seq;
      const dlg = document.createElement("dialog");
      dlg.className = "modal";
      dlg.setAttribute("role", "dialog");
      dlg.setAttribute("aria-modal", "true");
      dlg.setAttribute("aria-labelledby", titleId);

      const panel = document.createElement("div");
      panel.className = "modal-panel";

      const h = document.createElement("h2");
      h.className = "modal-title";
      h.id = titleId;
      h.textContent = opts.title || "";
      panel.append(h);

      if (opts.message) {
        const p = document.createElement("p");
        p.className = "modal-message";
        p.textContent = opts.message; // TEXT ONLY - never innerHTML
        panel.append(p);
      }

      const actions = document.createElement("div");
      actions.className = "modal-actions";

      let settled = false;
      const done = (value) => {
        if (settled) return;
        settled = true;
        resolve(value);
        dlg.close();
      };

      let primaryBtn = null;
      for (const b of opts.buttons) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className =
          b.variant === "danger"
            ? "btn-primary modal-danger"
            : b.variant === "primary"
              ? "btn-primary"
              : "btn-ghost";
        btn.textContent = b.label;
        btn.onclick = () => done(b.value);
        if (b.primary) primaryBtn = btn;
        actions.append(btn);
      }
      panel.append(actions);
      dlg.append(panel);

      // Esc fires the native 'cancel' event; map it to the cancel value.
      dlg.addEventListener("cancel", (e) => {
        e.preventDefault();
        done(opts.cancelValue);
      });
      // Click on the <dialog> backdrop (the element itself, not the panel) cancels.
      dlg.addEventListener("click", (e) => {
        if (e.target === dlg) done(opts.cancelValue);
      });
      // Whatever closes it, drop the node and ensure the promise resolves.
      dlg.addEventListener("close", () => {
        if (!settled) {
          settled = true;
          resolve(opts.cancelValue);
        }
        dlg.remove();
      });

      document.body.append(dlg);
      dlg.showModal();
      if (primaryBtn) primaryBtn.focus();
    });
  }

  // confirmDialog(title, message, { confirmLabel, cancelLabel, destructive }) -> Promise<bool>
  // Back-compat with the pre-existing call shape (title, message, label, isFinal).
  window.confirmDialog = function (title, message, a, b) {
    let confirmLabel = "OK";
    let cancelLabel = "Cancel";
    let destructive = false;
    if (typeof a === "string") {
      confirmLabel = a || "OK";
      destructive = !!b;
    } else if (a && typeof a === "object") {
      confirmLabel = a.confirmLabel || "OK";
      cancelLabel = a.cancelLabel || "Cancel";
      destructive = !!a.destructive;
    }
    return showDialog({
      title,
      message,
      cancelValue: false,
      buttons: [
        { label: cancelLabel, value: false, variant: "ghost" },
        { label: confirmLabel, value: true, variant: destructive ? "danger" : "primary", primary: true },
      ],
    });
  };

  // alertDialog(title, message, { okLabel }) -> Promise<void>
  window.alertDialog = function (title, message, opts) {
    const okLabel = (opts && opts.okLabel) || "OK";
    return showDialog({
      title,
      message,
      cancelValue: undefined,
      buttons: [{ label: okLabel, value: undefined, variant: "primary", primary: true }],
    }).then(() => undefined);
  };
})();
