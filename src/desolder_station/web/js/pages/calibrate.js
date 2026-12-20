// Calibrate page: jogging, go-to-pad, teach origin / pad / contact Z, camera view, tip-offset wizard, history.
import { api, post, safe, tokenQuery } from "../api.js";
import { h, num, store, toast, confirmDialog } from "../ui.js";
import { on } from "../ws.js";
import { mountCube } from "../cube.js";

export async function mount(root) {
  const snap = store.s.snap || {};
  const steps = snap.jog_steps_mm || [0.01, 0.05, 0.1, 0.5, 1, 5, 10];
  let step = steps.includes(0.1) ? 0.1 : steps[0], model = null, padId = null, busy = false, models = [];
  const modelSel = h("select", { onchange: () => loadModel(modelSel.value) });
  const padBody = h("tbody"), result = h("div", { class: "mono", style: { whiteSpace: "pre-wrap" } });
  const posBox = h("div", { class: "mono big" }), offBox = h("div", { class: "mono muted" }), histBody = h("tbody");
  const stepBtns = h("div", { class: "steps-sel" });
  const camToggle = h("button", { class: "btn", onclick: () => { store.set({ camMode: !store.s.camMode }); } });
  const zoom = h("input", { type: "range", min: 1, max: 6, step: 0.1, value: 1, oninput: () => { img.style.transform = `scale(${zoom.value})`; } });
  const camMsg = h("div", {}, "No camera");
  const img = h("img", { alt: "camera", class: "hidden", onerror: () => { img.classList.add("hidden"); camMsg.classList.remove("hidden"); }, onload: () => { img.classList.remove("hidden"); camMsg.classList.add("hidden"); } });
  const inclZ = h("input", { type: "checkbox" }), teachMode = h("select", {}, h("option", { value: "offset" }, "Store as calibration offset"), h("option", { value: "overwrite" }, "Overwrite pad coordinates in YAML"));
  const zScope = h("select", {}, h("option", { value: "model" }, "Contact Z for the model"), h("option", { value: "pad" }, "Contact Z for this pad only"));

  const jbtn = (label, axis, sign) => h("button", { class: "btn", onclick: () => jog(axis, sign) }, label);
  root.append(h("div", { class: "grid cols2" },
    h("div", { class: "card" }, h("h3", {}, "Jog"), posBox, offBox,
      h("div", { class: "row" }, stepBtns),
      h("div", { class: "row" },
        h("div", { class: "jog" }, h("span"), jbtn("Y+", "y", 1), h("span"), jbtn("X-", "x", -1), h("span", { class: "muted" }, "XY"), jbtn("X+", "x", 1), h("span"), jbtn("Y-", "y", -1), h("span")),
        h("div", { class: "jog", style: { gridTemplateColumns: "64px" } }, jbtn("Z+", "z", 1), h("span", { class: "muted" }, "Z"), jbtn("Z-", "z", -1))),
      h("div", { class: "kbd" }, "Keys: arrows = X/Y, PageUp/PageDown = Z, [ and ] = step size"),
      h("div", { class: "row" }, camToggle),
      h("div", { class: "muted" }, "Camera mode: jog and Go put the camera crosshair on the target; saving converts back to tip coordinates using the tip offset.")),
    h("div", { class: "card" }, h("h3", {}, "Camera"), h("div", { class: "cam" }, camMsg, img, h("div", { class: "cross" })),
      h("div", { class: "row" }, h("label", {}, "Zoom (client side)", zoom)))),
    h("div", { class: "grid cols2", style: { marginTop: "12px" } },
      h("div", { class: "card" }, h("h3", {}, "Pads / go to"),
        h("div", { class: "row" }, h("label", {}, "Model", modelSel)),
        h("div", { class: "scroll", style: { maxHeight: "260px", overflow: "auto" } }, h("table", {}, h("thead", {}, h("tr", {}, ["Pad", "X", "Y", "Cal dX/dY/dZ", ""].map((x) => h("th", {}, x)))), padBody)),
        h("div", { class: "row" },
          h("button", { class: "btn primary", onclick: () => go("safe") }, "Go to pad (safe Z)"),
          h("button", { class: "btn", onclick: () => go("approach") }, "Test touch (approach height only)"))),
      h("div", { class: "card" }, h("h3", {}, "Teach"),
        h("div", { class: "row" }, h("button", { class: "btn", onclick: () => teach({ kind: "origin", include_z: inclZ.checked }) }, "Set origin here"),
          h("label", { class: "check" }, inclZ, "also set origin Z")),
        h("div", { class: "row" }, h("button", { class: "btn", onclick: () => teach({ kind: "pad", pad_id: padId, mode: teachMode.value }) }, "Save pad XY here"), teachMode),
        h("div", { class: "row" }, h("button", { class: "btn", onclick: () => teach({ kind: "contact_z", pad_id: padId, scope: zScope.value }) }, "Save contact Z here"), zScope),
        h("h3", { style: { marginTop: "10px" } }, "Camera tip-offset wizard"),
        h("div", { class: "muted" }, "1) Put the iron TIP on a mark, press A.  2) Move until the camera centre is on the same mark, press B."),
        h("div", { class: "row" }, h("button", { class: "btn", onclick: () => teach({ kind: "tip_offset_a" }) }, "A: tip on mark"), h("button", { class: "btn", onclick: () => teach({ kind: "tip_offset_b" }) }, "B: camera on mark")),
        h("h3", { style: { marginTop: "10px" } }, "Result (before / after / delta)"), result)),
    h("div", { class: "card", style: { marginTop: "12px" } }, h("h3", {}, "Calibration history"),
      h("div", { class: "row" }, h("button", { class: "btn", onclick: undo }, "Undo last change")),
      h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["When (UTC)", "Model", "Change"].map((x) => h("th", {}, x)))), histBody))));
  img.src = "/camera/stream" + tokenQuery();
  const cubeHost = h("div");
  root.insertBefore(h("div", { class: "card", style: { marginTop: "12px" } }, h("h3", {}, "3D position (large moves, then fine-tune with jog)"), cubeHost), root.children[1]);
  const unmountCube = mountCube(cubeHost);

  function renderStepBtns() {
    stepBtns.replaceChildren(...steps.map((s) => h("button", { class: "btn small" + (s === step ? " on" : ""), onclick: () => { step = s; renderStepBtns(); } }, s + " mm")));
  }
  function renderPos() {
    const p = store.s.machine?.mpos || {}, off = store.s.snap?.camera_tip_offset || { x: 0, y: 0 };
    const cam = store.s.camMode;
    camToggle.textContent = cam ? "View: CAMERA centre (tap for Tip)" : "View: iron TIP (tap for Camera)";
    camToggle.classList.toggle("on", cam);
    const tip = cam ? { x: p.x - off.x, y: p.y - off.y } : p;
    posBox.textContent = `${cam ? "Target under crosshair" : "Tip"}  X${num(tip.x)} Y${num(tip.y)} Z${num(p.z)}`;
    offBox.textContent = `head X${num(p.x)} Y${num(p.y)} | tip offset X${num(off.x)} Y${num(off.y)} (tip = camera + offset)`;
  }
  async function jog(axis, sign) {
    if (busy) return; busy = true;
    try { await safe(() => post("/api/motion/jog", { axis, distance: sign * step, step })); } finally { busy = false; }
  }
  function onKey(e) {
    if (["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement?.tagName) && document.activeElement.type !== "range") return;
    const k = { ArrowLeft: ["x", -1], ArrowRight: ["x", 1], ArrowUp: ["y", 1], ArrowDown: ["y", -1], PageUp: ["z", 1], PageDown: ["z", -1] }[e.key];
    if (k) { e.preventDefault(); jog(...k); }
    else if (e.key === "[" || e.key === "]") { const i = steps.indexOf(step) + (e.key === "]" ? 1 : -1); step = steps[Math.max(0, Math.min(steps.length - 1, i))]; renderStepBtns(); }
  }
  document.addEventListener("keydown", onKey);

  async function loadList() {
    models = (await api("/api/models")).models;
    modelSel.replaceChildren(...models.map((m) => h("option", { value: m.id }, m.name)));
    if (models.length) await loadModel(models.some((m) => m.id === store.s.snap?.active_model) ? store.s.snap.active_model : models[0].id);
  }
  async function loadModel(id) {
    modelSel.value = id;
    const r = await api("/api/models/" + id);
    model = r.model; const cal = r.calibration || {};
    padId = model.pads[0]?.id;
    padBody.replaceChildren(...model.pads.map((p) => {
      const o = (cal.pads || {})[p.id] || {};
      return h("tr", { "data-pad": p.id, class: p.id === padId ? "sel" : "", onclick: () => { padId = p.id; padBody.querySelectorAll("tr").forEach((t) => t.classList.toggle("sel", t.dataset.pad === padId)); } },
        h("td", {}, p.id), h("td", { class: "mono" }, num(p.x, 2)), h("td", { class: "mono" }, num(p.y, 2)),
        h("td", { class: "mono" }, `${num(o.dx, 2)} / ${num(o.dy, 2)} / ${num(o.dz, 2)}`), h("td", {}, p.enabled ? "" : "(disabled)"));
    }));
    loadHistory();
  }
  async function loadHistory() {
    if (!model) return;
    const hst = (await api("/api/calibration/history?model_id=" + model.id)).history;
    histBody.replaceChildren(...hst.slice(0, 30).map((e) => h("tr", {}, h("td", { class: "mono" }, e.ts.replace("T", " ").slice(0, 19)), h("td", {}, e.model_id || "(global)"), h("td", {}, e.summary))));
  }
  async function go(level) {
    if (!padId) return toast("Select a pad first", "warn");
    await safe(() => post("/api/motion/goto", { model_id: model.id, pad_id: padId, level, camera_mode: store.s.camMode }),
      level === "approach" ? "At approach height. Check alignment, then jog or go back to safe Z." : undefined);
  }
  async function teach(body) {
    const r = await safe(() => post(`/api/calibration/${model.id}/teach`, { ...body, camera_mode: store.s.camMode }));
    if (!r || r === true) return;
    if (r.message) result.textContent = r.message;
    else result.textContent = `${r.entry.summary}\nbefore: ${JSON.stringify(r.before)}\nafter:  ${JSON.stringify(r.after)}\ndelta:  ${JSON.stringify(r.delta)}`;
    toast("Saved", "ok"); await loadModel(model.id);
  }
  async function undo() {
    if (!(await confirmDialog("Undo", "Revert the most recent calibration change?", "Undo"))) return;
    const r = await safe(() => post("/api/calibration/undo"));
    if (r && r !== true) { toast("Undid: " + r.undone.summary, "ok"); await loadModel(model.id); }
  }

  const unsub = store.on(renderPos), off = on("config_changed", (d) => { if (d.kind === "calibration" && model) loadModel(model.id); });
  renderStepBtns(); renderPos();
  try { await loadList(); } catch (e) { toast(e.message, "error", e.hint); }
  return () => { unsub(); off(); unmountCube(); document.removeEventListener("keydown", onKey); img.src = ""; };
}
