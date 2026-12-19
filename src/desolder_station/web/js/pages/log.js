// Log page: run history, per-step timeline, CSV export, event log with severity filter.
import { api, download, safe } from "../api.js";
import { h, store, toast, fmtTime } from "../ui.js";

export async function mount(root) {
  const runsBody = h("tbody"), detail = h("div"), evBody = h("tbody");
  const modelF = h("select", { onchange: loadRuns }, h("option", { value: "" }, "All models"));
  const resF = h("select", { onchange: loadRuns }, ["", "done", "aborted", "error", "running"].map((r) => h("option", { value: r }, r || "All results")));
  const lvlF = h("select", { onchange: loadEvents }, [["", "All levels"], ["info", "Info+"], ["warning", "Warnings+"], ["error", "Errors"]].map(([v, t]) => h("option", { value: v }, t)));
  root.append(h("div", { class: "card" }, h("h3", {}, "Run history"),
    h("div", { class: "row" }, modelF, resF, h("button", { class: "btn", onclick: loadRuns }, "Refresh")),
    h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["#", "Model", "Mode", "Started (UTC)", "Result", "Duration"].map((x) => h("th", {}, x)))), runsBody))),
    h("div", { class: "card", style: { marginTop: "12px" } }, detail),
    h("div", { class: "card", style: { marginTop: "12px" } }, h("h3", {}, "Event log"), h("div", { class: "row" }, lvlF, h("button", { class: "btn", onclick: loadEvents }, "Refresh")),
      h("div", { class: "scroll", style: { maxHeight: "360px", overflow: "auto" } }, h("table", {}, h("thead", {}, h("tr", {}, ["Time", "Level", "Source", "Message"].map((x) => h("th", {}, x)))), evBody))));

  async function loadRuns() {
    const q = new URLSearchParams(); if (modelF.value) q.set("model_id", modelF.value); if (resF.value) q.set("result", resF.value);
    const runs = (await api("/api/runs?" + q)).runs;
    const ids = [...new Set(runs.map((r) => r.model_id))];
    if (modelF.options.length === 1) ids.forEach((i) => modelF.append(h("option", { value: i }, i)));
    runsBody.replaceChildren(...runs.map((r) => h("tr", { style: { cursor: "pointer" }, onclick: () => open(r.id) },
      h("td", {}, r.id), h("td", {}, r.model_id), h("td", {}, r.mode), h("td", { class: "mono" }, r.started.replace("T", " ").slice(0, 19)),
      h("td", { class: r.result === "done" ? "ok-t" : r.result === "running" ? "" : "err-t" }, r.result), h("td", {}, r.duration_s != null ? fmtTime(r.duration_s) : "-"))));
  }
  async function open(id) {
    const r = await api("/api/runs/" + id);
    const total = r.steps.reduce((a, s) => a + (s.duration_s || 0), 0) || 1;
    detail.replaceChildren(h("h3", {}, `Run #${r.id} - ${r.model_id} - ${r.mode} - ${r.result}`), r.notes ? h("div", { class: "muted" }, r.notes) : null,
      h("div", { class: "row" }, h("button", { class: "btn", onclick: () => safe(() => download(`/api/runs/${id}/export.csv`, `run_${id}.csv`)) }, "Export CSV")),
      h("div", { class: "scroll", style: { maxHeight: "380px", overflow: "auto" } }, h("table", {}, h("thead", {}, h("tr", {}, ["#", "Step", "Pad", "Result", "Time s", "Timeline", "Detail"].map((x) => h("th", {}, x)))),
        h("tbody", {}, r.steps.map((s) => h("tr", { class: s.result === "error" ? "err" : "" }, h("td", {}, s.idx + 1), h("td", {}, `${s.step_type}: ${s.label}`), h("td", {}, s.pad_id || ""), h("td", {}, s.result),
          h("td", {}, (s.duration_s ?? 0).toFixed(1)), h("td", { style: { width: "25%" } }, h("div", { class: "progress" }, h("div", { style: { width: Math.max(1, 100 * s.duration_s / total) + "%", background: s.result === "error" ? "var(--danger)" : "var(--accent)" } }))), h("td", {}, s.detail || "")))))));
    detail.scrollIntoView({ behavior: "smooth" });
  }
  async function loadEvents() {
    const ev = (await api("/api/events?limit=300" + (lvlF.value ? "&level=" + lvlF.value : ""))).events;
    evBody.replaceChildren(...ev.map((e) => h("tr", { class: e.level === "error" ? "err" : "" }, h("td", { class: "mono" }, e.ts.replace("T", " ").slice(0, 19)), h("td", {}, e.level), h("td", {}, e.source), h("td", {}, e.message))));
  }
  try { await Promise.all([loadRuns(), loadEvents()]); } catch (e) { toast(e.message, "error", e.hint); }
  return () => {};
}
