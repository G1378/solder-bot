// App shell: top bar, E-STOP, routing, global websocket event handling, prompts.
import { api, auth, post, safe } from "./api.js";
import { $, h, num, store, toast, confirmDialog, choiceDialog, inputDialog } from "./ui.js";
import * as ws from "./ws.js";
import * as run from "./pages/run.js";
import * as axes from "./pages/axes.js";
import * as calibrate from "./pages/calibrate.js";
import * as models from "./pages/models.js";
import * as machine from "./pages/machine.js";
import * as logpage from "./pages/log.js";

const pages = { run, axes, calibrate, models, machine, log: logpage };
let unmount = null, current = "", shownPrompt = null;

// ------------------------------------------------------------------ theme
const theme = localStorage.getItem("ds_theme") || "dark";
document.documentElement.dataset.theme = theme;
$("#theme").onclick = () => {
  const t = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = t; localStorage.setItem("ds_theme", t);
};

// ------------------------------------------------------------------ E-STOP (websocket first, REST as fallback)
async function estop() {
  if (!ws.send({ type: "estop" })) await safe(() => post("/api/motion/stop"));
  toast("E-STOP sent. Motion is locked: press Unlock on the Machine page when safe.", "error");
}
$("#estop").addEventListener("pointerdown", (e) => { e.preventDefault(); estop(); });
$("#estop").addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); estop(); } });

// ------------------------------------------------------------------ top bar
function renderTop(s) {
  const m = s.machine || {};
  const c = $("#b-conn"), st = $("#b-state");
  c.textContent = m.connected ? (s.snap?.demo ? "DEMO (simulator)" : "Connected") : "Disconnected";
  c.className = "badge " + (m.connected ? (s.snap?.demo ? "warn" : "ok") : "danger");
  st.textContent = (m.state || "-").toUpperCase() + (m.homed ? " | homed" : " | not homed");
  st.className = "badge " + (m.state === "alarm" ? "danger" : m.state === "idle" ? "ok" : m.state === "disconnected" ? "muted" : "warn");
  const bld = s.snap?.build;
  $("#b-ver").textContent = bld ? "v" + bld.version : "v-";
  $("#b-ver").title = bld ? `Running from: ${bld.package_path}\nConfig: ${bld.config_dir}\nData: ${bld.data_dir}\nFeatures: ${bld.features.join(", ")}` : "";
  $("#b-model").textContent = "model: " + (s.snap?.active_model || "-");
  const p = m.mpos || {}, w = m.wpos || {};
  $("#b-pos").textContent = `M X${num(p.x)} Y${num(p.y)} Z${num(p.z)}  |  W X${num(w.x)} Y${num(w.y)} Z${num(w.z)}  F${num(m.feed, 0)}`;
  const alarm = $("#alarm");
  const msg = s.alarm?.message || (m.state === "alarm" ? m.last_error || "Controller in ALARM" : s.snap?.jog_locked ? "E-STOP active: motion locked" : "");
  alarm.classList.toggle("hidden", !msg);
  if (msg) {
    alarm.replaceChildren(h("span", {}, "ALARM: " + msg + (s.alarm?.hint ? "  ->  " + s.alarm.hint : "")), " ",
      h("button", { class: "btn small", onclick: async () => { if (await safe(() => post("/api/motion/unlock"), "Unlocked")) store.set({ alarm: null }); } }, "Unlock"));
  }
  const warn = $("#warn"), ws_ = (s.snap?.warnings || []).concat(s.snap?.camera && !s.snap.camera.available && s.snap.camera.enabled && false ? [] : []);
  warn.classList.toggle("hidden", !ws_.length);
  warn.textContent = ws_.join("  ");
  $("#wsbanner").classList.toggle("hidden", s.ws);
}
store.on(renderTop);

// ------------------------------------------------------------------ websocket events
ws.on("snapshot", (d) => { store.set({ snap: d, machine: d.machine, job: d.job, logs: d.recent_logs || [], alarm: store.s.alarm }); checkPrompt(d.job); });
ws.on("state", (d) => store.set({ machine: d }));
ws.on("position", (d) => store.set({ machine: { ...store.s.machine, ...d } }));
ws.on("job_progress", (d) => { store.set({ job: d }); checkPrompt(d); });
ws.on("log", (e) => store.set({ logs: [...store.s.logs.slice(-199), e] }));
ws.on("alarm", (d) => { store.set({ alarm: d }); toast(d.message, "error", d.hint); });
ws.on("connection", (d) => { if (!d.connected) toast("Controller disconnected: " + (d.reason || ""), "error", "Check the USB cable; the station reconnects automatically"); });
ws.on("config_changed", async () => { try { store.set({ snap: await api("/api/state") }); } catch { /* ignore */ } });

async function checkPrompt(job) {
  const p = job && job.prompt;
  if (!p) { shownPrompt = null; if ($("#dlg").open && $("#dlg").dataset.prompt) $("#dlg").close(); return; }
  if (shownPrompt === p.id) return;
  shownPrompt = p.id;
  const label = { confirm: "Confirm / continue", retry: "Retry", skip: "Skip pad", abort: "Abort job" };
  const cls = { confirm: "primary", retry: "primary", skip: "", abort: "danger" };
  $("#dlg").dataset.prompt = "1";
  const choice = await choiceDialog(p.kind === "error" ? "Error: operator decision needed" : "Operator action needed", p.message,
    p.options.map((o) => ({ label: label[o] || o, value: o, cls: cls[o] || "" })));
  delete $("#dlg").dataset.prompt;
  if (choice) await safe(() => post("/api/jobs/" + choice));
}

// ------------------------------------------------------------------ routing with unsaved-changes guard
async function route(fromGuard) {
  const name = (location.hash.replace(/^#\//, "") || "run").split("?")[0];
  if (name === current && !fromGuard) return;
  if (store.s.dirty && current) {
    if (!(await confirmDialog("Unsaved changes", "Leave this page and discard your changes?", "Discard", true))) {
      history.replaceState(null, "", "#/" + current); return;
    }
    store.set({ dirty: false });
  }
  if (unmount) { try { unmount(); } catch (e) { console.error(e); } unmount = null; }
  current = pages[name] ? name : "run";
  document.querySelectorAll("#nav a").forEach((a) => a.classList.toggle("active", a.getAttribute("href") === "#/" + current));
  const root = $("#page"); root.replaceChildren();
  unmount = (await pages[current].mount(root)) || null;
}
window.addEventListener("hashchange", () => route());
window.addEventListener("beforeunload", (e) => { if (store.s.dirty) { e.preventDefault(); e.returnValue = ""; } });

// ------------------------------------------------------------------ boot
async function boot() {
  try {
    const snap = await api("/api/state");
    store.set({ snap, machine: snap.machine, job: snap.job, logs: snap.recent_logs || [] });
  } catch (e) {
    if (e.status === 401) {
      const r = await inputDialog("Access token required", [{ key: "t", label: "Bearer token (server.auth_token)", value: "" }]);
      auth.token = r ? r.t : ""; return boot();
    }
    toast(e.message, "error", e.hint);
  }
  ws.connect((up) => store.set({ ws: up }));
  await route(true);
}
boot();
