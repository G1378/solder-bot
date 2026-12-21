// Machine page: connection, homing, outputs, tension test, console, GRBL settings, machine.yaml editor, demo toggle.
import { api, post, put, safe } from "../api.js";
import { h, store, toast, confirmDialog } from "../ui.js";

export async function mount(root) {
  let yamlText = "", history = [], hIdx = -1, editSettings = false, settings = {};
  const status = h("div", { class: "big" }), portSel = h("select"), portIn = h("input", { placeholder: "or type, e.g. COM4", style: { width: "150px" } }), errBox = h("div", { class: "errlist" });
  const outBox = h("div", { class: "row" }), consoleOut = h("div", { class: "logbox mono", style: { maxHeight: "260px" } });
  const consoleIn = h("input", { placeholder: "G-code or $ command, Enter to send", style: { flex: 1 }, onkeydown: consoleKey });
  const consoleSend = h("button", { class: "btn primary", onclick: sendConsole }, "Send");
  const setBody = h("tbody"), setWarn = h("div", { class: "warnlist" });
  const ta = h("textarea", { spellcheck: "false", oninput: () => { yamlText = ta.value; store.set({ dirty: true }); } });
  const demoChk = h("input", { type: "checkbox", onchange: async (e) => { if (!(await safe(() => post("/api/demo", { enabled: e.target.checked })))) e.target.checked = !e.target.checked; } });
  const editChk = h("input", { type: "checkbox", onchange: async (e) => {
    if (e.target.checked && !(await confirmDialog("Edit GRBL settings", "Wrong values can make the machine move incorrectly or ignore limits. Continue?", "Unlock editing", true))) { e.target.checked = false; return; }
    editSettings = e.target.checked; renderSettings(); } });
  const dSpeed = h("input", { type: "range", min: 1, max: 100, value: 50 }), dSpeedOut = h("span", { class: "mono" }, "50 %");
  dSpeed.oninput = () => { dSpeedOut.textContent = dSpeed.value + " %"; };
  const dDur = h("input", { type: "number", value: 5, min: 0.5, step: 0.5, style: { width: "90px" } });
  const dDepth = h("input", { type: "number", value: 1, min: 0.1, step: 0.1, style: { width: "90px" } });
  const dStatus = h("div", { class: "big" }), dInfo = h("div", { class: "muted" });
  const dEnable = h("button", { class: "btn primary", onclick: () => safe(() => post("/api/local-settings", { drill_enabled: true }), "Drill enabled") }, "Enable drill");
  const dMode = h("select", { onchange: () => safe(() => post("/api/local-settings", { drill_mode: dMode.value }), "Drill mode saved") },
    h("option", { value: "spindle_pwm" }, "Mode: spindle PWM (M3 S / M5)"), h("option", { value: "axis" }, "Mode: spare axis jog (FluidNC / 4-axis)"));
  const connInfo = h("div", { class: "muted" }), buildInfo = h("div", { class: "muted mono", style: { fontSize: "12px", wordBreak: "break-all" } });
  const b = (label, cls, fn) => h("button", { class: "btn " + cls, onclick: fn }, label);

  root.append(h("div", { class: "grid cols2" },
    h("div", { class: "card" }, h("h3", {}, "Connection"), status, connInfo,
      h("div", { class: "row" }, h("label", {}, "Serial port (detected)", portSel), h("label", {}, "Manual", portIn), b("Use port", "primary", usePort), b("Auto-detect", "", async () => { portIn.value = ""; await safe(() => post("/api/local-settings", { port: "" }), "Auto-detect on"); }), b("Refresh ports", "", loadPorts)),
      h("div", { class: "row" }, b("Connect", "primary", () => safe(() => post("/api/connection/connect"), "Connected")), b("Disconnect", "", () => safe(() => post("/api/connection/disconnect"))),
        b("Reconnect", "", async () => { await safe(() => post("/api/connection/disconnect")); await safe(() => post("/api/connection/connect"), "Connected"); })),
      h("div", { class: "row" }, b("Home", "primary", () => safe(() => post("/api/motion/home"), "Homed")), b("Unlock ($X)", "", () => safe(() => post("/api/motion/unlock"), "Unlocked")),
        b("Soft reset", "", () => safe(() => post("/api/motion/reset")))),
      h("label", { class: "check" }, demoChk, "Demo mode (use the built-in simulator instead of hardware)"), buildInfo),
    h("div", { class: "card" }, h("h3", {}, "Drill (filament pusher motor)"), dStatus, dInfo, h("div", { class: "row" }, dEnable, dMode),
      h("div", { class: "row" }, h("label", {}, "Speed", h("div", { class: "row" }, dSpeed, dSpeedOut)), h("label", {}, "Spin time s", dDur)),
      h("div", { class: "row" }, b("Spin", "primary", () => safe(() => post("/api/drill/start", { speed_pct: +dSpeed.value, duration_s: +dDur.value }))),
        b("STOP drill", "danger", () => safe(() => post("/api/drill/stop")))),
      h("div", { class: "row" }, h("label", {}, "Depth mm", dDepth),
        b("Drill here (plunge, retract)", "", async () => { if (await confirmDialog("Drill here", `Plunge ${dDepth.value} mm below the current Z at the current X/Y with the drill running?`, "Drill")) safe(() => post("/api/drill/cycle", { depth_mm: +dDepth.value, speed_pct: +dSpeed.value }), "Drill cycle done"); })),
      h("div", { class: "muted" }, "Position the bit over the spot and touch the surface (Calibrate page) before using Drill here: depth is measured from the current Z.")),
    h("div", { class: "card" }, h("h3", {}, "Outputs & tension"), outBox,
      h("div", { class: "row" }, b("Tension: engage", "", () => safe(() => post("/api/tension/engage"))), b("Tension: release", "", () => safe(() => post("/api/tension/release")))),
      h("div", { class: "muted", id: "tmode" }))),
    h("div", { class: "grid cols2", style: { marginTop: "12px" } },
      h("div", { class: "card" }, h("h3", {}, "Raw G-code console (disabled while a job runs)"), consoleOut, h("div", { class: "row" }, consoleIn, consoleSend)),
      h("div", { class: "card" }, h("h3", {}, "GRBL $ settings"), setWarn,
        h("div", { class: "row" }, b("Read settings", "", loadSettings), h("label", { class: "check" }, editChk, "Unlock editing")),
        h("div", { class: "scroll", style: { maxHeight: "260px", overflow: "auto" } }, h("table", {}, h("thead", {}, h("tr", {}, ["$", "Value"].map((x) => h("th", {}, x)))), setBody)))),
    h("div", { class: "card", style: { marginTop: "12px" } }, h("h3", {}, "machine.yaml"), errBox, ta,
      h("div", { class: "row" }, b("Save", "primary", saveYaml), b("Reload from disk", "", loadYaml))));

  function render() {
    const m = store.s.machine || {}, s = store.s.snap || {};
    status.textContent = `${m.connected ? "Connected" : "Disconnected"} | ${(m.state || "").toUpperCase()} | ${s.driver || ""}`;
    demoChk.checked = !!s.demo;
    const running = ["running", "paused", "preflight", "finishing"].includes(store.s.job?.state);
    consoleIn.disabled = consoleSend.disabled = running;
    consoleIn.placeholder = running ? "Disabled while a job is running" : "G-code or $ command, Enter to send";
    outBox.replaceChildren(...Object.entries(s.outputs || {}).map(([n, o]) => {
      const on = !!(m.outputs || {})[n];
      return h("button", { class: "btn" + (on ? " ok" : ""), disabled: !o.enabled, title: o.enabled ? "" : "Disabled in machine.yaml (enabled: false)",
        onclick: () => safe(() => post("/api/outputs/" + n, { on: !on })) }, `${n}: ${on ? "ON" : "OFF"}${o.enabled ? "" : " (disabled)"}`);
    }));
    const dr = s.drill || {};
    dEnable.classList.toggle("hidden", !!dr.enabled);
    if (dr.mode) dMode.value = dr.mode;
    const cn = s.connection || {}, bl = s.build || {};
    connInfo.textContent = `Port ${cn.port || "-"}${cn.resolved && cn.resolved !== cn.port ? " -> using " + cn.resolved : ""} @ ${cn.baud || "-"} baud` + (cn.overridden ? ` (saved override; machine.yaml says ${cn.file_port})` : "")
      + (m.connected ? "" : m.last_error ? `  |  LAST ERROR: ${m.last_error}` : "");
    buildInfo.textContent = `Build v${bl.version || "?"} | code: ${bl.package_path || "?"} | config: ${bl.config_dir || "?"}`;
    dStatus.textContent = !dr.enabled ? "Drill disabled" : m.drill_on ? `SPINNING at ${m.drill_speed || 0}%` : "Stopped";
    dStatus.className = "big " + (m.drill_on ? "err-t" : "");
    dInfo.textContent = dr.enabled ? `Mode ${dr.mode} | max run ${dr.max_run_s}s | max depth ${dr.max_depth_mm} mm` : "Press Enable drill (saved in data/local.json)";
    const tm = root.querySelector("#tmode"); if (tm) tm.textContent = "Tension mode: " + (s.tension_mode || "-") + (s.tension_mode === "passive" ? " (buttons do nothing in passive mode)" : "");
    setWarn.replaceChildren(...((m.settings_warnings) || []).map((w) => h("div", {}, "Warning: " + w)));
  }
  async function loadPorts() {
    const ports = await api("/api/ports");
    const cfg = store.s.snap?.connection?.port || (await api("/api/machine")).config.connection.port;
    const cfg0 = store.s.snap?.connection?.port;
    const opts = ports.map((p) => h("option", { value: p.device, selected: p.device === cfg }, `${p.device} ${p.description || ""}`));
    opts.unshift(h("option", { value: "" }, ports.length ? "(choose a port)" : "(no serial ports detected - plug in the board / install the CH340 driver)"));
    portSel.replaceChildren(...opts);
  }
  async function usePort() {
    const v = (portIn.value || portSel.value).trim();
    if (!v) return toast("Choose a detected port or type one (e.g. COM4) first", "warn");
    await safe(() => post("/api/local-settings", { port: v }), `Port ${v} saved (data/local.json); reconnecting`);
  }
  async function loadYaml() { yamlText = (await api("/api/machine")).yaml; ta.value = yamlText; errBox.replaceChildren(); store.set({ dirty: false }); }
  async function saveYaml() {
    try { const r = await put("/api/machine", { yaml: yamlText }); toast("machine.yaml saved" + (r.reconnected ? " (reconnecting)" : ""), "ok"); ta.value = r.yaml; store.set({ dirty: false }); errBox.replaceChildren(); }
    catch (e) { errBox.replaceChildren(...(e.errors.length ? e.errors : [{ loc: "", msg: e.message }]).map((x) => h("div", {}, `${x.loc}: ${x.msg}`))); toast("Not saved: " + e.message, "error", e.hint); }
  }
  async function sendConsole() {
    const line = consoleIn.value.trim(); if (!line) return;
    history.push(line); hIdx = history.length; consoleIn.value = "";
    consoleOut.append(h("div", {}, "> " + line));
    try { (await post("/api/console", { line })).lines.forEach((l) => consoleOut.append(h("div", { class: "muted" }, l))); }
    catch (e) { consoleOut.append(h("div", { class: "error" }, e.message + (e.hint ? " - " + e.hint : ""))); }
    consoleOut.scrollTop = consoleOut.scrollHeight;
  }
  function consoleKey(e) {
    if (e.key === "Enter") sendConsole();
    else if (e.key === "ArrowUp" && history.length) { hIdx = Math.max(0, hIdx - 1); consoleIn.value = history[hIdx]; e.preventDefault(); }
    else if (e.key === "ArrowDown" && history.length) { hIdx = Math.min(history.length, hIdx + 1); consoleIn.value = history[hIdx] || ""; e.preventDefault(); }
  }
  async function loadSettings() { const r = await safe(() => api("/api/grbl/settings")); if (r && r !== true) { settings = r.settings; renderSettings(); } }
  function renderSettings() {
    setBody.replaceChildren(...Object.entries(settings).sort((a, b) => a[0] - b[0]).map(([k, v]) => {
      const inp = h("input", { value: v, disabled: !editSettings });
      inp.onchange = async () => { if (await safe(() => put("/api/grbl/settings/" + k, { value: inp.value, confirm: true }), `$${k} written`)) loadSettings(); };
      return h("tr", {}, h("td", { class: "mono" }, "$" + k), h("td", {}, inp));
    }));
  }

  const unsub = store.on(render); render();
  try { await loadPorts(); await loadYaml(); } catch (e) { toast(e.message, "error", e.hint); }
  return () => unsub();
}
