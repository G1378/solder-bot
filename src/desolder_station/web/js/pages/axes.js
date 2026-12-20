// Axes page: is the head in a known position, 3D cube move, travel limits (max "endstop" points), steps/mm check.
import { api, post, safe } from "../api.js";
import { h, num, store, toast, confirmDialog } from "../ui.js";
import { on } from "../ws.js";
import { mountCube } from "../cube.js";

// Stock Geeetech A10 values (DEFAULT_AXIS_STEPS_PER_UNIT in Configuration.h). Edit them if you changed the firmware.
const STOCK_STEPS = { x: 80.3, y: 80.8, z: 400 };

export async function mount(root) {
  let st = null, timer = null;
  const banner = h("div", { class: "banner warn" });
  const cubeHost = h("div");
  const limBody = h("tbody");
  const axisSel = h("select", { onchange: onAxisChange }, ["x", "y", "z"].map((a) => h("option", { value: a }, a.toUpperCase())));
  const distIn = h("input", { type: "number", value: 100, step: 1, style: { width: "90px" } });
  const stepsIn = h("input", { type: "number", value: STOCK_STEPS.x, step: 0.01, style: { width: "110px" } });
  const measIn = h("input", { type: "number", step: 0.01, placeholder: "e.g. 99.2", style: { width: "110px" } });
  const out = h("div", { class: "mono", style: { whiteSpace: "pre-wrap" } });
  const b = (label, cls, fn, extra = {}) => h("button", { class: "btn " + cls, onclick: fn, ...extra }, label);

  root.append(banner,
    h("div", { class: "grid cols2" },
      h("div", { class: "card" }, h("h3", {}, "3D position (large moves)"),
        h("div", { class: "muted" }, "Drag the blue point, then press Go. The head lifts to safe Z, travels, then lowers. Home first so the position is known."),
        cubeHost),
      h("div", { class: "card" }, h("h3", {}, "Travel limits (max end of each axis)"),
        h("div", { class: "muted" }, "Zero is set by the min endstops when you press Home. The far end has no switch, so record it here: jog or use the cube to the farthest safe point, then press Record. The app will refuse any move past it."),
        h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["Axis", "Min", "machine.yaml max", "Calibrated max", "Head now", ""].map((x) => h("th", {}, x)))), limBody)),
        h("div", { class: "row" }, b("Clear all calibrated limits", "", clearAll)),
        h("div", { class: "muted" }, "Calibrated values are stored in data/calibration.json, appear in Calibration history on the Calibrate page and can be undone there."))),
    h("div", { class: "card", style: { marginTop: "12px" } }, h("h3", {}, "Steps per mm check"),
      h("ol", { class: "muted" },
        h("li", {}, "Home. Put a mark (tape, pencil) on the carriage and a ruler or calipers next to it."),
        h("li", {}, "Press Move to send the axis the distance below, then measure how far it really went."),
        h("li", {}, "Type that measured distance and press Calculate.")),
      h("div", { class: "row" },
        h("label", {}, "Axis", axisSel), h("label", {}, "Distance to command (mm)", distIn),
        h("label", {}, "Current steps/mm", stepsIn), b("Move", "primary", measure)),
      h("div", { class: "row" }, h("label", {}, "Measured distance (mm)", measIn), b("Calculate", "", calc)),
      out));

  const unmountCube = mountCube(cubeHost);

  function onAxisChange() { stepsIn.value = STOCK_STEPS[axisSel.value]; }

  async function refresh() {
    try { st = await api("/api/calibration/machine/status"); } catch (e) { return; }
    render();
  }
  function render() {
    if (!st) return;
    banner.className = "banner " + (st.ready ? "ok-banner" : "warn");
    banner.style.background = st.ready ? "var(--ok)" : "";
    banner.style.color = st.ready ? "#06210f" : "";
    banner.textContent = st.ready
      ? `Head position is KNOWN (homed). Now at X${num(st.position.x, 2)} Y${num(st.position.y, 2)} Z${num(st.position.z, 2)}.`
      : "Head position is NOT known: " + st.reasons.join("; ");
    limBody.replaceChildren(...["x", "y", "z"].map((k) => {
      const c = st.configured[k], cal = st.calibrated[k];
      return h("tr", {}, h("td", {}, k.toUpperCase()), h("td", { class: "mono" }, num(c.min, 1)), h("td", { class: "mono" }, num(c.max, 1)),
        h("td", { class: "mono" }, cal == null ? "-" : num(cal, 2)), h("td", { class: "mono" }, num(st.position[k], 2)),
        h("td", {}, h("div", { class: "row" },
          b("Record current as max", "small primary", () => record(k), { disabled: !st.ready }),
          b("Clear", "small", () => clear(k), { disabled: cal == null }))));
    }));
  }
  async function record(k) {
    const v = st.position[k];
    if (!(await confirmDialog(`Record ${k.toUpperCase()} max`, `Use ${num(v, 2)} mm as the maximum travel of ${k.toUpperCase()}? The app will refuse any move beyond it. Make sure the head is at the farthest point that is still safe (clear of the frame and any hardware).`, "Record"))) return;
    if (await safe(() => post("/api/calibration/machine/limit", { axis: k }), `${k.toUpperCase()} max recorded`)) refresh();
  }
  async function clear(k) { if (await safe(() => post("/api/calibration/machine/limit/clear", { axis: k }), "Cleared")) refresh(); }
  async function clearAll() {
    if (!(await confirmDialog("Clear limits", "Forget all calibrated limits and use machine.yaml again?", "Clear", true))) return;
    if (await safe(() => post("/api/calibration/machine/limit/clear", {}), "Cleared")) refresh();
  }
  async function measure() {
    const axis = axisSel.value, distance = parseFloat(distIn.value);
    if (!distance) return toast("Enter a distance", "warn");
    if (!(await confirmDialog("Measuring move", `Move ${axis.toUpperCase()} by ${distance} mm from the current position? Keep clear of the frame.`, "Move"))) return;
    const r = await safe(() => post("/api/calibration/machine/measure-move", { axis, distance }));
    if (r && r !== true) out.textContent = `Moved ${axis.toUpperCase()} from ${num(r.from, 2)} to ${num(r.to, 2)} (${distance} mm commanded). Measure the real distance and press Calculate.`;
    refresh();
  }
  async function calc() {
    const body = { axis: axisSel.value, commanded: Math.abs(parseFloat(distIn.value)), measured: Math.abs(parseFloat(measIn.value)), current_steps_per_mm: parseFloat(stepsIn.value) };
    const r = await safe(() => post("/api/calibration/machine/steps-check", body));
    if (!r || r === true) return;
    out.textContent = `Error: ${r.error_mm} mm (${r.error_pct} %)\nNew steps/mm for ${body.axis.toUpperCase()}: ${r.new}   (was ${r.current})\n\n` +
      `To keep it: ${r.firmware_line} in Configuration.h and reflash.\nTo try it now (lost at reset): ${r.temporary_gcode}  (send in the Machine page console)\n` +
      (Math.abs(r.error_pct) < 0.2 ? "\nThis axis is already accurate to within 0.2 %. No change needed." : "");
  }

  const unsub = store.on(() => { clearTimeout(timer); timer = setTimeout(refresh, 250); });
  const off = on("config_changed", (d) => { if (d.kind === "calibration" || d.kind === "machine") refresh(); });
  await refresh();
  return () => { unsub(); off(); clearTimeout(timer); unmountCube(); };
}
