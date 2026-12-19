// Models page: list, create/duplicate/delete, structured form, raw YAML tab, pad table editor, pad map, import/export.
import { api, del, download, post, put, safe } from "../api.js";
import { h, store, toast, confirmDialog, inputDialog, num } from "../ui.js";

const DEFAULT_FIELDS = [["approach_height_mm", "Approach height mm"], ["contact_press_mm", "Contact press mm"], ["dwell_s", "Dwell s"],
  ["retract_after_s", "Retract after s"], ["touch_pattern", "Touch pattern", ["static", "circle"]], ["circle_radius_mm", "Circle radius mm"],
  ["tip_clean_every_n_pads", "Clean tip every N pads"], ["resolder_hold_wire", "Resolder: hold wire", "bool"]];

export async function mount(root) {
  let list = [], cur = null, data = null, yamlText = "", cal = {}, tab = "form", selPad = null, vTimer = null, validation = { errors: [], warnings: [] };
  const listBody = h("div"), editor = h("div"), valBox = h("div");
  const canvas = h("canvas", { width: 640, height: 420, onclick: canvasClick });
  const fileIn = h("input", { type: "file", accept: ".yaml,.yml,text/yaml", class: "hidden", onchange: importFile });
  root.append(h("div", { class: "grid", style: { gridTemplateColumns: "minmax(220px,300px) 1fr" } },
    h("div", { class: "card" }, h("h3", {}, "Models"), listBody,
      h("div", { class: "row" }, h("button", { class: "btn primary", onclick: newBlank }, "New (blank)"), h("button", { class: "btn", onclick: () => fileIn.click() }, "Import YAML")), fileIn),
    h("div", {}, editor)));

  const setDirty = (d) => store.set({ dirty: d });
  const markDirty = () => { setDirty(true); scheduleValidate(); drawMap(); };

  async function loadList(select) {
    const r = await api("/api/models"); list = r.models;
    listBody.replaceChildren(...list.map((m) => h("div", { class: "row" },
      h("button", { class: "btn" + (cur === m.id ? " on" : ""), style: { flex: 1, textAlign: "left" }, onclick: () => open(m.id) }, `${m.name} (${m.pads} pads)`))),
      ...Object.entries(r.errors || {}).map(([f, e]) => h("div", { class: "errlist" }, `${f}: ${e.map((x) => x.loc + ": " + x.msg).join("; ")}`)));
    if (select) await open(select, true); else if (!cur && list.length) await open(list[0].id, true);
  }
  async function open(id, force) {
    if (!force && store.s.dirty && !(await confirmDialog("Unsaved changes", "Discard the changes to the current model?", "Discard", true))) return;
    const r = await api("/api/models/" + id);
    cur = id; data = structuredClone(r.model); yamlText = r.yaml; cal = r.calibration || {}; selPad = data.pads[0]?.id; tab = "form";
    validation = { errors: [], warnings: r.warnings || [] }; setDirty(false); render(); loadList_highlight();
  }
  function loadList_highlight() { listBody.querySelectorAll("button").forEach((b, i) => b.classList.toggle("on", list[i]?.id === cur)); }

  // ---------------------------------------------------------------- form helpers
  function inp(obj, key, { type = "text", opt = false, step = "any", onchg } = {}) {
    const el = h("input", { type: type === "number" ? "number" : "text", step, value: obj[key] ?? "" });
    el.oninput = () => {
      if (el.value === "" && opt) delete obj[key]; else obj[key] = type === "number" ? parseFloat(el.value) : el.value;
      if (type === "number" && el.value !== "" && Number.isNaN(obj[key])) el.classList.add("bad"); else el.classList.remove("bad");
      markDirty(); onchg && onchg();
    };
    return el;
  }
  function sel(obj, key, opts, opt = false) {
    const el = h("select", {}, opt ? h("option", { value: "" }, "(default)") : null, opts.map((o) => h("option", { value: o, selected: obj[key] === o }, o)));
    el.onchange = () => { if (el.value === "") delete obj[key]; else obj[key] = el.value; markDirty(); };
    return el;
  }
  function chk(obj, key) {
    return h("input", { type: "checkbox", checked: !!obj[key], onchange: (e) => { obj[key] = e.target.checked; markDirty(); } });
  }
  const lab = (t, el) => h("label", {}, t, el);

  // ---------------------------------------------------------------- render
  function render() {
    if (!data) { editor.replaceChildren(h("div", { class: "card" }, "No model selected.")); return; }
    editor.replaceChildren(
      h("div", { class: "card" },
        h("div", { class: "tabs" }, ["form", "yaml"].map((t) => h("button", { class: "btn" + (tab === t ? " on" : ""), onclick: () => switchTab(t) }, t === "form" ? "Form" : "Raw YAML"))),
        h("div", { class: "row" },
          h("button", { class: "btn primary", onclick: save }, "Save"), h("button", { class: "btn", onclick: () => open(cur, true) }, "Revert"),
          h("button", { class: "btn", onclick: duplicate }, "Duplicate"), h("button", { class: "btn", onclick: () => safe(() => download(`/api/models/${cur}/export.yaml`, cur + ".yaml")) }, "Export YAML"),
          h("button", { class: "btn danger", onclick: remove }, "Delete")),
        valBox, tab === "form" ? formView() : yamlView()));
    renderVal(); drawMap();
  }
  async function switchTab(t) {
    if (t === tab) return;
    if (store.s.dirty) { toast("Save (or revert) your changes before switching tabs so both views stay in sync.", "warn"); return; }
    tab = t; render();
  }
  function renderVal() {
    valBox.replaceChildren(...validation.errors.map((e) => h("div", { class: "errlist" }, `${e.loc}: ${e.msg}`)),
      ...validation.warnings.map((w) => h("div", { class: "warnlist" }, "Warning: " + w)));
  }
  function scheduleValidate() {
    clearTimeout(vTimer);
    vTimer = setTimeout(async () => {
      try {
        const r = await api("/api/models/validate", { method: "POST", body: tab === "yaml" ? { yaml: yamlText } : { data } });
        validation = { errors: r.errors, warnings: r.warnings };
      } catch (e) { validation = { errors: [{ loc: "request", msg: e.message }], warnings: [] }; }
      renderVal();
    }, 350);
  }
  function yamlView() {
    const ta = h("textarea", { spellcheck: "false" }); ta.value = yamlText;
    ta.oninput = () => { yamlText = ta.value; setDirty(true); scheduleValidate(); };
    return ta;
  }
  function formView() {
    const d = data;
    const pads = h("tbody");
    const rebuildPads = () => {
      pads.replaceChildren(...d.pads.flatMap((p, i) => {
        const more = h("tr", { class: "hidden", "data-more": p.id }, h("td", { colspan: 14 }, h("div", { class: "row" },
          lab("Approach mm", inp(p, "approach_height_mm", { type: "number", opt: true })), lab("Press mm", inp(p, "contact_press_mm", { type: "number", opt: true })),
          lab("Retract after s", inp(p, "retract_after_s", { type: "number", opt: true })), lab("Pattern", sel(p, "touch_pattern", ["static", "circle"], true)),
          lab("Clean tip after", chk(p, "clean_after")), lab("Notes", inp(p, "notes")))));
        return [h("tr", { "data-pad": p.id, class: selPad === p.id ? "sel" : "", onclick: () => selectPad(p.id) },
          h("td", {}, chk(p, "enabled")), h("td", {}, inp(p, "id", { onchg: () => { if (selPad !== p.id) selPad = p.id; } })), h("td", {}, inp(p, "name")),
          h("td", {}, inp(p, "x", { type: "number" })), h("td", {}, inp(p, "y", { type: "number" })), h("td", {}, inp(p, "z_contact_offset", { type: "number" })),
          h("td", {}, sel(p, "action", ["desolder", "resolder", "both"])), h("td", {}, inp(p, "dwell_s", { type: "number", opt: true })),
          h("td", {}, sel(p, "wire_pull", ["none", "tension"])), h("td", {}, inp(p, "pull_delay_s", { type: "number", opt: true })), h("td", {}, inp(p, "group")),
          h("td", {}, h("button", { class: "btn small", title: "Per-pad overrides", onclick: (e) => { e.stopPropagation(); more.classList.toggle("hidden"); } }, "...")),
          h("td", {}, h("button", { class: "btn small", onclick: (e) => { e.stopPropagation(); move(i, -1); } }, "Up"), h("button", { class: "btn small", onclick: (e) => { e.stopPropagation(); move(i, 1); } }, "Down")),
          h("td", {}, h("button", { class: "btn small danger", onclick: async (e) => { e.stopPropagation(); if (await confirmDialog("Remove pad", `Remove ${p.id}?`, "Remove", true)) { d.pads.splice(i, 1); rebuildPads(); markDirty(); } } }, "Del"))), more];
      }));
    };
    const move = (i, dir) => { const j = i + dir; if (j < 0 || j >= d.pads.length) return; [d.pads[i], d.pads[j]] = [d.pads[j], d.pads[i]]; rebuildPads(); markDirty(); };
    rebuildPads();
    const seq = h("input", { value: (d.sequence || []).join(", ") });
    seq.oninput = () => { d.sequence = seq.value.split(",").map((s) => s.trim()).filter(Boolean); markDirty(); };
    return h("div", {},
      h("div", { class: "row" }, lab("Id (fixed)", h("input", { value: d.id, disabled: true })), lab("Name", inp(d, "name")), lab("Notes", inp(d, "notes"))),
      h("h3", {}, "Template"),
      h("div", { class: "row" }, lab("Template id", inp(d.template, "id")), lab("Description / photo link", inp(d.template, "description")),
        ["x", "y", "z"].map((k) => lab("Origin " + k.toUpperCase() + " mm", inp(d.template.origin, k, { type: "number" })))),
      h("h3", {}, "Iron"), h("div", { class: "row" }, lab("Setpoint C (info)", inp(d.iron, "setpoint_c", { type: "number" })), lab("Tip", inp(d.iron, "tip"))),
      h("h3", {}, "Defaults"),
      h("div", { class: "row" }, DEFAULT_FIELDS.map(([k, t, o]) => lab(t, o === "bool" ? chk(d.defaults, k) : Array.isArray(o) ? sel(d.defaults, k, o) : inp(d.defaults, k, { type: "number" })))),
      h("h3", {}, "Pads"),
      h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["On", "Id", "Name", "X", "Y", "Z off", "Action", "Dwell s", "Pull", "Pull delay", "Group", "More", "Order", ""].map((x) => h("th", {}, x)))), pads)),
      h("div", { class: "row" }, h("button", { class: "btn", onclick: () => { let n = d.pads.length + 1; while (d.pads.some((p) => p.id === "PAD_" + n)) n++; d.pads.push({ id: "PAD_" + n, name: "", x: 0, y: 0, z_contact_offset: 0, action: "desolder", wire_pull: "none", group: "", enabled: true, notes: "" }); render(); markDirty(); } }, "Add pad"),
        lab("Sequence (comma separated pad ids, optional)", seq)),
      h("h3", {}, "Pad map (datum at origin, click a pad to select; crosshair = live iron position)"), canvas);
  }
  function selectPad(id) {
    selPad = id;
    editor.querySelectorAll("tr[data-pad]").forEach((t) => t.classList.toggle("sel", t.dataset.pad === id)); drawMap();
  }

  // ---------------------------------------------------------------- pad map
  function mapGeom() {
    const pads = data?.pads || []; if (!pads.length) return null;
    const xs = pads.map((p) => +p.x || 0).concat(0), ys = pads.map((p) => +p.y || 0).concat(0);
    const minx = Math.min(...xs) - 5, maxx = Math.max(...xs) + 5, miny = Math.min(...ys) - 5, maxy = Math.max(...ys) + 5;
    const k = Math.min(canvas.width / (maxx - minx), canvas.height / (maxy - miny));
    return { k, tx: (x) => (x - minx) * k, ty: (y) => canvas.height - (y - miny) * k, minx, miny };
  }
  function drawMap() {
    if (tab !== "form" || !data) return;
    const g = mapGeom(), c = canvas.getContext("2d"), css = getComputedStyle(document.documentElement);
    c.clearRect(0, 0, canvas.width, canvas.height); if (!g) return;
    c.strokeStyle = css.getPropertyValue("--border"); c.fillStyle = css.getPropertyValue("--text"); c.font = "12px sans-serif";
    c.beginPath(); c.moveTo(g.tx(0) - 8, g.ty(0)); c.lineTo(g.tx(0) + 8, g.ty(0)); c.moveTo(g.tx(0), g.ty(0) - 8); c.lineTo(g.tx(0), g.ty(0) + 8); c.stroke();
    c.fillText("datum", g.tx(0) + 6, g.ty(0) - 6);
    for (const p of data.pads) {
      const x = g.tx(+p.x || 0), y = g.ty(+p.y || 0);
      c.beginPath(); c.arc(x, y, p.id === selPad ? 9 : 6, 0, 7);
      c.fillStyle = p.id === selPad ? css.getPropertyValue("--accent") : p.enabled ? css.getPropertyValue("--ok") : css.getPropertyValue("--muted"); c.fill();
      c.fillStyle = css.getPropertyValue("--text"); c.fillText(p.id, x + 10, y + 4);
    }
    const o = cal.origin || data.template.origin, m = store.s.machine?.mpos;
    if (m && m.x != null) {
      const x = g.tx(m.x - o.x), y = g.ty(m.y - o.y);
      c.strokeStyle = css.getPropertyValue("--danger"); c.lineWidth = 2; c.beginPath(); c.moveTo(x - 10, y); c.lineTo(x + 10, y); c.moveTo(x, y - 10); c.lineTo(x, y + 10); c.stroke(); c.lineWidth = 1;
    }
  }
  function canvasClick(e) {
    const g = mapGeom(); if (!g) return;
    const r = canvas.getBoundingClientRect(), sx = canvas.width / r.width, px = (e.clientX - r.left) * sx, py = (e.clientY - r.top) * sx;
    let best = null, bd = 18;
    for (const p of data.pads) { const d = Math.hypot(g.tx(+p.x) - px, g.ty(+p.y) - py); if (d < bd) { bd = d; best = p.id; } }
    if (best) selectPad(best);
  }

  // ---------------------------------------------------------------- actions
  async function save() {
    const body = tab === "yaml" ? { yaml: yamlText } : { data };
    try {
      const r = await put("/api/models/" + cur, body);
      toast("Saved " + cur, "ok"); setDirty(false); validation = { errors: [], warnings: r.warnings || [] };
      await open(cur, true); await loadList();
    } catch (e) {
      validation = { errors: e.errors.length ? e.errors : [{ loc: "save", msg: e.message }], warnings: [] }; renderVal();
      toast("Not saved: " + (e.errors[0] ? `${e.errors[0].loc}: ${e.errors[0].msg}` : e.message), "error", e.hint);
    }
  }
  async function newBlank() {
    if (store.s.dirty && !(await confirmDialog("Unsaved changes", "Discard the current edits?", "Discard", true))) return;
    const r = await inputDialog("New model", [{ key: "id", label: "Model id (letters, digits, _ - .)", placeholder: "brand_model" }, { key: "name", label: "Display name" }]);
    if (!r || !r.id) return;
    setDirty(false);
    const res = await safe(() => post("/api/models", { id: r.id, name: r.name || r.id }), "Model created");
    if (res) await loadList(r.id);
  }
  async function duplicate() {
    const r = await inputDialog("Duplicate model", [{ key: "id", label: "New model id" }, { key: "name", label: "New name", value: data.name + " (copy)" }]);
    if (!r || !r.id) return;
    const res = await safe(() => post(`/api/models/${cur}/duplicate`, { new_id: r.id, name: r.name }), "Duplicated");
    if (res) { setDirty(false); await loadList(r.id); }
  }
  async function remove() {
    if (!(await confirmDialog("Delete model", `Delete ${cur}? A .deleted.bak copy stays on disk. Calibration data is kept.`, "Delete", true))) return;
    if (await safe(() => del("/api/models/" + cur), "Deleted")) { setDirty(false); cur = null; data = null; await loadList(); render(); }
  }
  async function importFile() {
    const f = fileIn.files[0]; fileIn.value = ""; if (!f) return;
    const text = await f.text();
    const v = await api("/api/models/validate", { method: "POST", body: { yaml: text } });
    if (!v.ok) return toast("Import failed: " + v.errors.map((e) => `${e.loc}: ${e.msg}`).join("; "), "error", "Fix the YAML file and import again");
    const res = await safe(() => post("/api/models", { yaml: text }), "Model imported");
    if (res) await loadList(res.id);
  }

  const unsub = store.on((s) => { if (tab === "form") drawMap(); });
  try { await loadList(); } catch (e) { toast(e.message, "error", e.hint); }
  return () => { unsub(); clearTimeout(vTimer); };
}
