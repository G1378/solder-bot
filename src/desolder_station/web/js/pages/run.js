// Run page: model/mode selection, plan preview, checklist, live job control.
import { api, post, safe, tokenQuery } from "../api.js";
import { h, fmtTime, num, store, toast } from "../ui.js";
import { on } from "../ws.js";

const MODES = [["auto", "Full auto"], ["step", "Step-by-step (confirm each pad)"], ["single", "Single pad"],
  ["dry_run", "Dry run (no contact)"], ["simulate", "Simulate (built-in simulator)"]];

export async function mount(root) {
  let models = [], model = null, plan = null, ticked = new Set(), selected = new Set(), lastJobPlanId = null;
  const modelSel = h("select", { onchange: () => loadModel(modelSel.value) });
  const modeSel = h("select", { onchange: () => { ticked.clear(); refreshPlan(); } }, MODES.map(([v, t]) => h("option", { value: v }, t)));
  const info = h("div", { class: "muted" });
  const padBody = h("tbody");
  const checklistBox = h("div");
  const warnBox = h("div", { class: "warnlist" });
  const stepsBody = h("tbody");
  const stepsWrap = h("div", { class: "steps scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["#", "Step", "Pad", "Est s"].map((x) => h("th", {}, x)))), stepsBody));
  const bar = h("div", {}), stateLine = h("div", { class: "big" }), stepLine = h("div", { class: "muted" }), etaLine = h("div", { class: "muted" });
  const logBox = h("div", { class: "logbox mono" });
  const btn = (label, cls, fn) => h("button", { class: "btn " + cls, onclick: fn }, label);
  const bStart = btn("Start", "primary", start), bPause = btn("Pause", "", () => safe(() => post("/api/jobs/pause")));
  const bResume = btn("Resume", "ok", () => safe(() => post("/api/jobs/resume"))), bAbort = btn("Abort", "danger", () => safe(() => post("/api/jobs/abort")));
  const camMsg = h("div", {}, "No camera");
  const img = h("img", { alt: "camera", class: "hidden", onerror: () => { img.classList.add("hidden"); camMsg.classList.remove("hidden"); }, onload: () => { img.classList.remove("hidden"); camMsg.classList.add("hidden"); } });

  root.append(h("div", { class: "grid cols2" },
    h("div", { class: "card" }, h("h3", {}, "Job"),
      h("div", { class: "row" }, h("label", {}, "Model", modelSel), h("label", {}, "Mode", modeSel)), info,
      h("h3", { style: { marginTop: "12px" } }, "Pads (untick to skip in this run only)"),
      h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["Run", "Pad", "Action", "X", "Y"].map((x) => h("th", {}, x)))), padBody)),
      h("h3", { style: { marginTop: "12px" } }, "Preflight checklist"), checklistBox, warnBox,
      h("div", { class: "row" }, bStart, bPause, bResume, bAbort)),
    h("div", { class: "card" }, h("h3", {}, "Progress"), stateLine, h("div", { class: "progress" }, bar), stepLine, etaLine,
      h("h3", { style: { marginTop: "12px" } }, "Camera"), h("div", { class: "cam" }, camMsg, img, h("div", { class: "cross" })))),
    h("div", { class: "grid cols2", style: { marginTop: "12px" } },
      h("div", { class: "card" }, h("h3", {}, "Planned steps"), stepsWrap),
      h("div", { class: "card" }, h("h3", {}, "Log"), logBox)));
  img.src = "/camera/stream" + tokenQuery();

  function curMode() { return modeSel.value; }
  function padIds() { return model ? model.pads.filter((p) => selected.has(p.id)).map((p) => p.id) : []; }

  async function loadList() {
    models = (await api("/api/models")).models;
    modelSel.replaceChildren(...models.map((m) => h("option", { value: m.id }, `${m.name} [${m.template_id}]`)));
    if (!models.length) { info.textContent = "No valid models found. Create one on the Models page."; return; }
    await loadModel(store.s.snap?.active_model && models.some((m) => m.id === store.s.snap.active_model) ? store.s.snap.active_model : models[0].id);
  }
  async function loadModel(id) {
    modelSel.value = id; ticked.clear();
    model = (await api("/api/models/" + id)).model;
    selected = new Set(model.pads.filter((p) => p.enabled).map((p) => p.id));
    info.replaceChildren(h("div", {}, `Template ${model.template.id}: ${model.template.description || ""}`),
      h("div", {}, `Iron: ${model.iron.setpoint_c} C, tip ${model.iron.tip || "n/a"}`), model.notes ? h("div", {}, model.notes) : null);
    renderPads(); await refreshPlan();
    safe(() => post("/api/active-model", { model_id: id }));
  }
  function renderPads() {
    padBody.replaceChildren(...model.pads.map((p) => h("tr", { "data-pad": p.id },
      h("td", {}, h("input", { type: "checkbox", checked: selected.has(p.id), onchange: (e) => { e.target.checked ? selected.add(p.id) : selected.delete(p.id); refreshPlan(); } })),
      h("td", {}, p.id + (p.name ? " (" + p.name + ")" : "")), h("td", {}, p.action),
      h("td", { class: "mono" }, num(p.x, 2)), h("td", { class: "mono" }, num(p.y, 2)))));
  }
  async function refreshPlan() {
    if (store.s.job.state && ["running", "paused", "preflight", "finishing"].includes(store.s.job.state)) return;
    warnBox.replaceChildren();
    if (!model) return;
    try {
      plan = await api("/api/jobs/plan", { method: "POST", body: { model_id: model.id, mode: curMode(), pad_ids: padIds() } });
      renderSteps(plan.steps); renderChecklist();
      warnBox.replaceChildren(...(plan.warnings || []).map((w) => h("div", {}, "Warning: " + w)));
    } catch (e) {
      plan = null; stepsBody.replaceChildren(); checklistBox.replaceChildren();
      warnBox.replaceChildren(h("div", { class: "errlist" }, e.message));
    }
    renderLive();
  }
  function renderSteps(steps) {
    stepsBody.replaceChildren(...steps.map((s) => h("tr", { "data-i": s.index }, h("td", {}, s.index + 1), h("td", {}, `${s.type}: ${s.label}`), h("td", {}, s.pad_id || ""), h("td", {}, num(s.est_s, 1)))));
  }
  function renderChecklist() {
    const required = plan?.checklist_required;
    checklistBox.replaceChildren(...(plan?.checklist || []).map((c) => h("label", { class: "check" },
      h("input", { type: "checkbox", checked: ticked.has(c.id), onchange: (e) => { e.target.checked ? ticked.add(c.id) : ticked.delete(c.id); renderLive(); } }), c.text)),
      required ? null : h("div", { class: "muted" }, "Checklist is not required for this mode."));
  }
  async function start() {
    await safe(() => post("/api/jobs/start", { model_id: model.id, mode: curMode(), pad_ids: padIds(), checklist: [...ticked] }));
  }

  function renderLive() {
    const j = store.s.job || { state: "idle" };
    const active = ["preflight", "running", "paused", "finishing"].includes(j.state);
    if (active && j.plan && j.run_id !== lastJobPlanId) { lastJobPlanId = j.run_id; renderSteps(j.plan.steps); }
    const allTicked = !plan?.checklist_required || (plan?.checklist || []).every((c) => ticked.has(c.id));
    bStart.disabled = active || !plan || !allTicked || !padIds().length;
    bPause.disabled = j.state !== "running" || j.pause_requested;
    bResume.disabled = !(j.state === "paused" && !j.prompt);
    bAbort.disabled = !active;
    stateLine.textContent = `${j.state.toUpperCase()}${j.mode && j.state !== "idle" ? " (" + j.mode + ")" : ""}`;
    stateLine.className = "big " + (j.state === "error" ? "err-t" : j.state === "done" ? "ok-t" : "");
    bar.style.width = (j.pct || 0) + "%";
    stepLine.textContent = j.step ? `Step ${j.index + 1}/${j.total_steps}: ${j.step.type} ${j.step.label}${j.pad_id ? " [" + j.pad_id + "]" : ""}` : (j.reason || "");
    etaLine.textContent = active ? `${num(j.pct, 0)}%  |  elapsed ${fmtTime(j.elapsed_s)}  |  ETA ${fmtTime(j.eta_s)}` : j.reason ? `Result: ${j.reason}` : "";
    stepsBody.querySelectorAll("tr").forEach((tr) => {
      const i = +tr.dataset.i;
      tr.className = !active && j.state === "idle" ? "" : i < j.index ? "done" : i === j.index ? (j.state === "error" ? "err" : "cur") : "";
    });
    const cur = stepsBody.querySelector("tr.cur"); if (cur) cur.scrollIntoView({ block: "nearest" });
    padBody.querySelectorAll("tr").forEach((tr) => tr.classList.toggle("cur", active && tr.dataset.pad === j.pad_id));
  }
  function renderLog() {
    logBox.replaceChildren(...store.s.logs.slice(-40).map((l) => h("div", { class: l.level }, `${l.ts.slice(11, 19)} [${l.source}] ${l.message}`)));
    logBox.scrollTop = logBox.scrollHeight;
  }

  const unsub = store.on(() => { renderLive(); renderLog(); });
  const off = on("config_changed", (d) => { if (d.kind === "model" || d.kind === "calibration") loadList().catch(() => {}); });
  try { await loadList(); } catch (e) { toast(e.message, "error", e.hint); }
  renderLive(); renderLog();
  return () => { unsub(); off(); img.src = ""; };
}
