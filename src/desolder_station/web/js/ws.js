// Reconnecting WebSocket with a visible banner.
import { auth, tokenQuery } from "./api.js";

const handlers = new Map();
let sock = null, delay = 500, onStatus = () => {};
export function on(type, fn) { (handlers.get(type) || handlers.set(type, new Set()).get(type)).add(fn); return () => handlers.get(type).delete(fn); }
export function send(obj) { if (sock && sock.readyState === 1) { sock.send(JSON.stringify(obj)); return true; } return false; }
export function connect(statusCb) {
  onStatus = statusCb || onStatus;
  const proto = location.protocol === "https:" ? "wss" : "ws";
  sock = new WebSocket(`${proto}://${location.host}/ws${tokenQuery()}`);
  sock.onopen = () => { delay = 500; onStatus(true); };
  sock.onmessage = (ev) => {
    let m; try { m = JSON.parse(ev.data); } catch { return; }
    (handlers.get(m.type) || []).forEach((f) => f(m.data));
    (handlers.get("*") || []).forEach((f) => f(m.type, m.data));
  };
  sock.onclose = () => { onStatus(false); setTimeout(() => connect(), delay); delay = Math.min(delay * 2, 8000); };
  sock.onerror = () => sock.close();
}
