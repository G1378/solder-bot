// REST client with bearer token support and human-readable errors.
import { toast } from "./ui.js";

export const auth = {
  get token() { return localStorage.getItem("ds_token") || ""; },
  set token(v) { v ? localStorage.setItem("ds_token", v) : localStorage.removeItem("ds_token"); },
};
export class ApiError extends Error {
  constructor(status, detail) { super(detail.message || `HTTP ${status}`); this.status = status; this.hint = detail.hint || ""; this.errors = detail.errors || []; }
}
export async function api(path, { method = "GET", body, raw = false } = {}) {
  const headers = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (auth.token) headers.Authorization = "Bearer " + auth.token;
  let res;
  try { res = await fetch(path, { method, headers, body: body !== undefined ? JSON.stringify(body) : undefined }); }
  catch (e) { throw new ApiError(0, { message: "Cannot reach the station", hint: "Check the network connection and that the service is running" }); }
  if (!res.ok) {
    let d = {};
    try { d = (await res.json()).detail || {}; } catch { /* not json */ }
    if (typeof d === "string") d = { message: d };
    throw new ApiError(res.status, d);
  }
  if (raw) return res;
  return res.status === 204 ? null : res.json();
}
/** Call an API function; on failure show a toast and return undefined. */
export async function safe(fn, okMsg) {
  try { const r = await fn(); if (okMsg) toast(okMsg, "ok"); return r === undefined ? true : r; }
  catch (e) { toast(e.message, "error", e.hint); return undefined; }
}
export const post = (p, body = {}) => api(p, { method: "POST", body });
export const put = (p, body) => api(p, { method: "PUT", body });
export const del = (p) => api(p, { method: "DELETE" });
export const tokenQuery = () => (auth.token ? `?token=${encodeURIComponent(auth.token)}` : "");

/** Download an authenticated resource as a file. */
export async function download(path, filename) {
  const res = await api(path, { raw: true });
  const url = URL.createObjectURL(await res.blob());
  const a = Object.assign(document.createElement("a"), { href: url, download: filename });
  document.body.append(a); a.click(); a.remove(); URL.revokeObjectURL(url);
}
