// 3D position cube: drag the target point inside the work volume, then press Go.
// Pure canvas + plain JS (no libraries, no build step). The projection helpers are exported so they can be unit tested.
import { post, safe } from "./api.js";
import { h, num, store, toast, confirmDialog } from "./ui.js";

const C30 = Math.cos(Math.PI / 6), S30 = 0.5;

/** Isometric projection with the same mm scale on every axis. Returns screen px relative to the view origin. */
export function project(x, y, z, view) {
  return { sx: view.ox + (x - y) * C30 * view.s, sy: view.oy + (x + y) * S30 * view.s - z * view.s };
}

/** Inverse of project() for a point on the horizontal plane at height z. */
export function unprojectXY(sx, sy, z, view) {
  const a = (sx - view.ox) / (C30 * view.s);        // x - y
  const b = ((sy - view.oy) / view.s + z) / S30;    // x + y
  return { x: (a + b) / 2, y: (b - a) / 2 };
}

/** Choose scale and origin so the whole box [0..X]x[0..Y]x[0..Z] fits the canvas with a margin. */
export function fitView(lim, w, h_, margin = 34) {
  const X = lim.x.max - lim.x.min, Y = lim.y.max - lim.y.min, Z = lim.z.max - lim.z.min;
  const wMM = (X + Y) * C30, hMM = (X + Y) * S30 + Z;
  const s = Math.min((w - 2 * margin) / wMM, (h_ - 2 * margin) / hMM);
  // centre the projected box; the box corner (min,min,min) maps to the origin ox,oy (+ the Z height above it)
  const ox = w / 2 - ((X - Y) / 2) * C30 * s, oy = (h_ - hMM * s) / 2 + Z * s;
  return { s, ox, oy, x0: lim.x.min, y0: lim.y.min, z0: lim.z.min };
}

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

export function mountCube(host) {
  const canvas = h("canvas", { width: 640, height: 420, style: { cursor: "crosshair", touchAction: "none" } });
  const info = h("div", { class: "mono" });
  const msg = h("div", { class: "muted" });
  const lowChk = h("input", { type: "checkbox", onchange: onLowToggle });
  const releaseChk = h("input", { type: "checkbox" });
  const modeBtns = {};
  let mode = "xy", target = null, drag = null, lowZ = false, view = null, busy = false;
  const inp = {};
  for (const k of ["x", "y", "z"]) {
    inp[k] = h("input", { type: "number", step: "0.1", style: { width: "92px" }, onchange: () => { target[k] = parseFloat(inp[k].value) || 0; clampTarget(); draw(); sync(); } });
  }
  const goBtn = h("button", { class: "btn primary", onclick: () => go() }, "Go (safe path)");
  const headBtn = h("button", { class: "btn", onclick: () => { target = { ...pos() }; clampTarget(); draw(); sync(); } }, "Target = head");
  const setMode = (m) => { mode = m; for (const [k, b] of Object.entries(modeBtns)) b.classList.toggle("on", k === m); };
  for (const [k, label] of [["xy", "Drag: X / Y (floor)"], ["z", "Drag: Z (height)"]]) {
    modeBtns[k] = h("button", { class: "btn small" + (k === mode ? " on" : ""), onclick: () => setMode(k) }, label);
  }

  host.append(canvas,
    h("div", { class: "row" }, modeBtns.xy, modeBtns.z, headBtn),
    h("div", { class: "row" },
      ...["x", "y", "z"].map((k) => h("label", {}, k.toUpperCase() + " target (mm)", inp[k])), goBtn),
    h("div", { class: "row" },
      h("label", { class: "check" }, releaseChk, "Move when I let go of the point"),
      h("label", { class: "check" }, lowChk, "Allow low Z (below safe height)")),
    info, msg);

  // ---------------------------------------------------------------- state helpers
  const snap = () => store.s.snap || {};
  const mach = () => store.s.machine || {};
  const pos = () => ({ x: mach().mpos?.x ?? 0, y: mach().mpos?.y ?? 0, z: mach().mpos?.z ?? 0 });
  const limits = () => snap().limits || { x: { min: 0, max: 220 }, y: { min: 0, max: 220 }, z: { min: 0, max: 100 } };
  const safeZ = () => snap().safe_z ?? 60;
  const known = () => !!mach().connected && !!mach().homed && ["idle", "run", "jog"].includes(mach().state) && !store.s.snap?.jog_locked;
  const zMin = () => (lowZ ? limits().z.min : Math.min(Math.max(limits().z.min, safeZ()), limits().z.max));
  function clampTarget() {
    const L = limits();
    target.x = clamp(target.x, L.x.min, L.x.max); target.y = clamp(target.y, L.y.min, L.y.max);
    target.z = clamp(target.z, zMin(), L.z.max);
  }
  function sync() { for (const k of ["x", "y", "z"]) if (document.activeElement !== inp[k]) inp[k].value = num(target[k], 1); }

  async function onLowToggle() {
    if (lowChk.checked && !(await confirmDialog("Allow low Z", "With this on, the cube can command the tip below safe height. Make sure nothing is under the tip at the target. Use jog for fine work near the board.", "Allow", true))) { lowChk.checked = false; return; }
    lowZ = lowChk.checked; if (target) { clampTarget(); sync(); draw(); }
  }

  // ---------------------------------------------------------------- drawing
  const css = (n) => getComputedStyle(document.documentElement).getPropertyValue(n).trim() || "#888";
  function resizeCanvas() {
    const w = Math.max(320, Math.floor(host.clientWidth || 640)), hgt = Math.round(w * 0.66);
    if (canvas.width !== w || canvas.height !== hgt) { canvas.width = w; canvas.height = hgt; }
  }
  function draw() {
    resizeCanvas();
    const L = limits(), ctx = canvas.getContext("2d");
    view = fitView(L, canvas.width, canvas.height);
    const P = (x, y, z) => project(x - view.x0, y - view.y0, z - view.z0, view);
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    const muted = css("--muted"), accent = css("--accent"), danger = css("--danger"), ok = css("--ok"), border = css("--border");
    const X = [L.x.min, L.x.max], Y = [L.y.min, L.y.max], Z = [L.z.min, L.z.max];
    const line = (a, b, col, w = 1, dash = []) => { ctx.beginPath(); ctx.setLineDash(dash); ctx.strokeStyle = col; ctx.lineWidth = w; ctx.moveTo(a.sx, a.sy); ctx.lineTo(b.sx, b.sy); ctx.stroke(); ctx.setLineDash([]); };
    // floor grid every 20 mm
    for (let x = Math.ceil(X[0] / 20) * 20; x <= X[1]; x += 20) line(P(x, Y[0], Z[0]), P(x, Y[1], Z[0]), border, 1);
    for (let y = Math.ceil(Y[0] / 20) * 20; y <= Y[1]; y += 20) line(P(X[0], y, Z[0]), P(X[1], y, Z[0]), border, 1);
    // box edges
    const c = (xi, yi, zi) => P(X[xi], Y[yi], Z[zi]);
    for (const [a, b] of [[[0, 0, 0], [1, 0, 0]], [[1, 0, 0], [1, 1, 0]], [[1, 1, 0], [0, 1, 0]], [[0, 1, 0], [0, 0, 0]],
      [[0, 0, 1], [1, 0, 1]], [[1, 0, 1], [1, 1, 1]], [[1, 1, 1], [0, 1, 1]], [[0, 1, 1], [0, 0, 1]],
      [[0, 0, 0], [0, 0, 1]], [[1, 0, 0], [1, 0, 1]], [[1, 1, 0], [1, 1, 1]], [[0, 1, 0], [0, 1, 1]]]) line(c(...a), c(...b), muted, 1.2);
    // safe-Z plane
    const sz = clamp(safeZ(), Z[0], Z[1]);
    ctx.beginPath(); ctx.fillStyle = "rgba(245,176,49,0.10)";
    const q = [P(X[0], Y[0], sz), P(X[1], Y[0], sz), P(X[1], Y[1], sz), P(X[0], Y[1], sz)];
    ctx.moveTo(q[0].sx, q[0].sy); q.slice(1).forEach((p) => ctx.lineTo(p.sx, p.sy)); ctx.closePath(); ctx.fill();
    ctx.setLineDash([5, 4]); ctx.strokeStyle = css("--warn"); ctx.lineWidth = 1; ctx.stroke(); ctx.setLineDash([]);
    ctx.fillStyle = muted; ctx.font = "12px system-ui,sans-serif";
    ctx.fillText("safe Z " + num(safeZ(), 0), q[1].sx + 6, q[1].sy);
    // axis labels and origin
    const o = P(X[0], Y[0], Z[0]);
    ctx.fillText("X " + X[1], P(X[1], Y[0], Z[0]).sx + 6, P(X[1], Y[0], Z[0]).sy + 14);
    ctx.fillText("Y " + Y[1], P(X[0], Y[1], Z[0]).sx - 34, P(X[0], Y[1], Z[0]).sy + 14);
    ctx.fillText("Z " + Z[1], P(X[0], Y[0], Z[1]).sx + 6, P(X[0], Y[0], Z[1]).sy - 4);
    ctx.fillText("0", o.sx - 12, o.sy + 14);
    const dot = (p, col, r, fill = true) => { ctx.beginPath(); ctx.arc(p.sx, p.sy, r, 0, 7); if (fill) { ctx.fillStyle = col; ctx.fill(); } else { ctx.strokeStyle = col; ctx.lineWidth = 2; ctx.stroke(); } };
    const stand = (p3, col) => { const f = P(p3.x, p3.y, Z[0]); line(P(p3.x, p3.y, p3.z), f, col, 1, [3, 3]); ctx.beginPath(); ctx.ellipse(f.sx, f.sy, 9, 4.5, 0, 0, 7); ctx.strokeStyle = col; ctx.lineWidth = 1.5; ctx.stroke(); };
    const hd = pos();
    stand(hd, ok); dot(P(hd.x, hd.y, hd.z), ok, 6);
    if (target) {
      const low = target.z < safeZ() - 0.01, col = low ? danger : accent;
      stand(target, col); dot(P(target.x, target.y, target.z), col, 9); dot(P(target.x, target.y, target.z), "#fff", 3);
      if (drag) { dot(P(target.x, target.y, target.z), col, 14, false); }
    }
    if (!known()) {
      ctx.fillStyle = "rgba(0,0,0,0.55)"; ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.fillStyle = "#fff"; ctx.font = "bold 16px system-ui,sans-serif"; ctx.textAlign = "center";
      ctx.fillText("Head position unknown: press Home first", canvas.width / 2, canvas.height / 2); ctx.textAlign = "left";
    }
    const calib = Object.keys(snap().calibrated_limits || {});
    info.textContent = `Head X${num(hd.x, 1)} Y${num(hd.y, 1)} Z${num(hd.z, 1)}  |  limits X${L.x.max} Y${L.y.max} Z${L.z.max}` +
      (calib.length ? `  (calibrated: ${calib.join(",").toUpperCase()})` : "  (from machine.yaml, not calibrated)");
    goBtn.disabled = !known() || busy;
    for (const k of ["x", "y", "z"]) inp[k].disabled = !known();
    msg.textContent = known() ? (lowZ ? "Low Z allowed: the tip may descend at the target. Check it is clear." : "Moves stay at or above safe Z. Use jog for fine work near the board.") : "";
  }

  // ---------------------------------------------------------------- pointer handling
  function toLocal(e) {
    const r = canvas.getBoundingClientRect();
    return { sx: (e.clientX - r.left) * canvas.width / r.width, sy: (e.clientY - r.top) * canvas.height / r.height };
  }
  function applyPointer(p, start) {
    const L = limits();
    if (mode === "xy") {
      const u = unprojectXY(p.sx, p.sy, target.z - view.z0, view);
      target.x = u.x + view.x0; target.y = u.y + view.y0;
    } else {
      // vertical drag: screen dy -> dZ (1 px = 1/s mm)
      target.z = start.z - (p.sy - start.sy) / view.s;
    }
    clampTarget();
  }
  canvas.addEventListener("pointerdown", (e) => {
    if (!known()) return;
    if (!target) target = { ...pos() };
    canvas.setPointerCapture(e.pointerId);
    const p = toLocal(e);
    // grabbing the point itself in Z mode keeps its position; in XY mode a click on the floor jumps the point there
    drag = { start: { sy: p.sy, z: target.z } };
    applyPointer(p, drag.start); sync(); draw();
  });
  canvas.addEventListener("pointermove", (e) => {
    if (!drag) return;
    applyPointer(toLocal(e), drag.start); sync(); draw();
  });
  const end = async () => { if (!drag) return; drag = null; draw(); if (releaseChk.checked) await go(); };
  canvas.addEventListener("pointerup", end);
  canvas.addEventListener("pointercancel", () => { drag = null; draw(); });

  // ---------------------------------------------------------------- go
  async function go() {
    if (!target || busy || !known()) return;
    clampTarget();
    const cur = pos();
    if (target.z < safeZ() - 0.01 && !(await confirmDialog("Descend to low Z",
      `The tip will move to X${num(target.x, 1)} Y${num(target.y, 1)} then descend to Z${num(target.z, 1)}. Is the area under the tip clear?`, "Move", true))) return;
    busy = true; draw();
    try {
      const r = await safe(() => post("/api/motion/goto", { x: round(target.x), y: round(target.y), z: round(target.z) }));
      if (r) toast(`Moved to X${num(target.x, 1)} Y${num(target.y, 1)} Z${num(target.z, 1)}`, "ok");
    } finally { busy = false; draw(); }
  }
  const round = (v) => Math.round(v * 100) / 100;

  const unsub = store.on(() => { if (!drag) { if (!target) target = { ...pos() }; draw(); } });
  const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(() => draw()) : null;
  if (ro) ro.observe(host);
  target = { ...pos() }; clampTarget(); sync(); draw();
  return () => { unsub(); if (ro) ro.disconnect(); };
}
