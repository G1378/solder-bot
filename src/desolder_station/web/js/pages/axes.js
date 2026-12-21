// Axes page: live position, homing, jogging X/Y/Z and the drill (filament pusher motor) controls.
import { post, safe } from "../api.js";
import { h, num, store, confirmDialog } from "../ui.js";

export async function mount(root) {
  const steps = store.s.snap?.jog_steps_mm || [0.01, 0.05, 0.1, 0.5, 1, 5, 10];
  let step = steps.includes(1) ? 1 : steps[0], busy = false;
  const pos = h("div", { class: "mono big" }), sub = h("div", { class: "mono muted" }), stepBtns = h("div", { class: "steps-sel" });
  const dSpeed = h("input", { type: "range", min: 1, max: 100, value: store.s.snap?.drill?.default_speed_pct || 50 });
  const dSpeedOut = h("span", { class: "mono" }), dDur = h("input", { type: "number", value: 5, min: 0.5, step: 0.5, style: { width: "90px" } });
  const dDepth = h("input", { type: "number", value: 1, min: 0.1, step: 0.1, style: { width: "90px" } });
  const dStatus = h("div", { class: "big" }), dInfo = h("div", { class: "muted" });
  const dEnable = h("button", { class: "btn primary hidden", onclick: () => safe(() => post("/api/local-settings", { drill_enabled: true }), "Drill enabled") }, "Enable drill");
  dSpeed.oninput = () => { dSpeedOut.textContent = dSpeed.value + " %"; }; dSpeed.oninput();
  const b = (label, cls, fn) => h("button", { class: "btn " + cls, onclick: fn }, label);
  const jb = (label, axis, sign) => h("button", { class: "btn", onclick: () => jog(axis, sign) }, label);

  root.append(h("div", { class: "grid cols2" },
    h("div", { class: "card" }, h("h3", {}, "Axes"), pos, sub,
      h("div", { class: "row" }, b("Home all", "primary", () => safe(() => post("/api/motion/home"), "Homed")), b("Unlock", "", () => safe(() => post("/api/motion/unlock"), "Unlocked"))),
      h("div", { class: "row" }, stepBtns),
      h("div", { class: "row" },
        h("div", { class: "jog" }, h("span"), jb("Y+", "y", 1), h("span"), jb("X-", "x", -1), h("span", { class: "muted" }, "XY"), jb("X+", "x", 1), h("span"), jb("Y-", "y", -1), h("span")),
        h("div", { class: "jog", style: { gridTemplateColumns: "64px" } }, jb("Z+", "z", 1), h("span", { class: "muted" }, "Z"), jb("Z-", "z", -1))),
      h("div", { class: "kbd" }, "Keys: arrows = X/Y, PageUp/PageDown = Z, [ and ] = step size. XY moves below safe Z are limited to small steps.")),
    h("div", { class: "card" }, h("h3", {}, "Drill (filament pusher motor)"), dStatus, dInfo, dEnable,
      h("div", { class: "row" }, h("label", {}, "Speed", h("div", { class: "row" }, dSpeed, dSpeedOut)), h("label", {}, "Spin time s", dDur)),
      h("div", { class: "row" }, b("Spin", "primary", () => safe(() => post("/api/drill/start", { speed_pct: +dSpeed.value, duration_s: +dDur.value }))), b("STOP drill", "danger", () => safe(() => post("/api/drill/stop")))),
      h("div", { class: "row" }, h("label", {}, "Depth mm", dDepth),
        b("Drill here (plunge, retract)", "", async () => { if (await confirmDialog("Drill here", `Plunge ${dDepth.value} mm below the current Z with the drill running?`, "Drill")) safe(() => post("/api/drill/cycle", { depth_mm: +dDepth.value, speed_pct: +dSpeed.value }), "Drill cycle done"); })),
      h("div", { class: "muted" }, "Touch the surface first: depth is measured from the current Z."))));

  function renderSteps() { stepBtns.replaceChildren(...steps.map((s) => h("button", { class: "btn small" + (s === step ? " on" : ""), onclick: () => { step = s; renderSteps(); } }, s + " mm"))); }
  async function jog(axis, sign) { if (busy) return; busy = true; try { await safe(() => post("/api/motion/jog", { axis, distance: sign * step, step })); } finally { busy = false; } }
  function onKey(e) {
    if (["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement?.tagName) && document.activeElement.type !== "range") return;
    const k = { ArrowLeft: ["x", -1], ArrowRight: ["x", 1], ArrowUp: ["y", 1], ArrowDown: ["y", -1], PageUp: ["z", 1], PageDown: ["z", -1] }[e.key];
    if (k) { e.preventDefault(); jog(...k); }
    else if (e.key === "[" || e.key === "]") { const i = steps.indexOf(step) + (e.key === "]" ? 1 : -1); step = steps[Math.max(0, Math.min(steps.length - 1, i))]; renderSteps(); }
  }
  document.addEventListener("keydown", onKey);
  function render() {
    const m = store.s.machine || {}, p = m.mpos || {}, dr = store.s.snap?.drill || {};
    pos.textContent = `X ${num(p.x)}   Y ${num(p.y)}   Z ${num(p.z)}`;
    sub.textContent = `${(m.state || "").toUpperCase()} | ${m.homed ? "homed" : "not homed"} | feed ${num(m.feed, 0)}`;
    dStatus.textContent = !dr.enabled ? "Drill disabled" : m.drill_on ? `SPINNING at ${m.drill_speed || 0}%` : "Stopped";
    dStatus.className = "big " + (m.drill_on ? "err-t" : "");
    dEnable.classList.toggle("hidden", !!dr.enabled);
    dInfo.textContent = dr.enabled ? `Mode ${dr.mode} | max run ${dr.max_run_s}s | max depth ${dr.max_depth_mm} mm` : "The drill is switched off. Press Enable drill (saved in data/local.json), then pick the mode on the Machine page.";
  }
  const unsub = store.on(render); renderSteps(); render();
  return () => { unsub(); document.removeEventListener("keydown", onKey); };
}
