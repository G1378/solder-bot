// Shared UI helpers: DOM builder, toasts, dialogs, global store.
export function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === false || v == null) continue;
    if (k === "class") el.className = v;
    else if (k === "style" && typeof v === "object") Object.assign(el.style, v);
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else if (k === "value") el.value = v;
    else if (k === "checked" || k === "disabled" || k === "selected") el[k] = !!v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid == null || kid === false) continue;
    el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
export const $ = (sel, root = document) => root.querySelector(sel);
export const num = (v, d = 3) => (v == null || Number.isNaN(+v) ? "-" : (+v).toFixed(d));
export const fmtTime = (s) => { s = Math.max(0, Math.round(s || 0)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; };

export function toast(message, kind = "info", hint = "", ms = 6000) {
  const el = h("div", { class: `toast ${kind}` }, h("div", {}, message), hint ? h("div", { class: "hint" }, "Suggestion: " + hint) : null);
  $("#toasts").append(el);
  const t = setTimeout(() => el.remove(), kind === "error" ? Math.max(ms, 9000) : ms);
  el.addEventListener("click", () => { clearTimeout(t); el.remove(); });
}

function openDialog(content) {
  const d = $("#dlg");
  d.replaceChildren(content);
  if (!d.open) d.showModal();
  return d;
}
/** Non-blocking confirmation dialog. Resolves true/false. */
export function confirmDialog(title, text, okLabel = "OK", danger = false) {
  return new Promise((resolve) => {
    const d = openDialog(h("div", {}, h("h2", {}, title), h("p", {}, text),
      h("div", { class: "row" },
        h("button", { class: "btn", onclick: () => { d.close(); resolve(false); } }, "Cancel"),
        h("button", { class: "btn " + (danger ? "danger" : "primary"), onclick: () => { d.close(); resolve(true); } }, okLabel))));
    d.onclose = () => resolve(false);
  });
}
/** Dialog with arbitrary buttons [{label, value, cls}] -> Promise(value). */
export function choiceDialog(title, text, buttons) {
  return new Promise((resolve) => {
    const d = openDialog(h("div", {}, h("h2", {}, title), h("p", {}, text),
      h("div", { class: "row" }, buttons.map((b) => h("button", { class: "btn " + (b.cls || ""), onclick: () => { d.close(); resolve(b.value); } }, b.label)))));
    d.onclose = () => resolve(null);
  });
}
export function inputDialog(title, fields) {
  return new Promise((resolve) => {
    const inputs = fields.map((f) => h("input", { value: f.value || "", placeholder: f.placeholder || "", "data-k": f.key }));
    const d = openDialog(h("div", {}, h("h2", {}, title),
      fields.map((f, i) => h("label", { class: "muted" }, f.label, h("br"), inputs[i])),
      h("div", { class: "row" },
        h("button", { class: "btn", onclick: () => { d.close(); resolve(null); } }, "Cancel"),
        h("button", { class: "btn primary", onclick: () => { d.close(); resolve(Object.fromEntries(inputs.map((i) => [i.dataset.k, i.value.trim()]))); } }, "OK"))));
    d.onclose = () => resolve(null);
  });
}

/** Global store: snapshot of /api/state kept live by websocket events. */
export const store = {
  s: { machine: { state: "disconnected", mpos: {}, wpos: {}, outputs: {} }, job: { state: "idle" }, logs: [], alarm: null, ws: false, dirty: false, camMode: false },
  subs: new Set(),
  set(patch) { Object.assign(this.s, patch); this.subs.forEach((f) => f(this.s)); },
  on(fn) { this.subs.add(fn); return () => this.subs.delete(fn); },
};
