// rojoBridge.js - B.A.D. Studio client for the single-hub rojo_bridge (port 8787).
// Override with VITE_ROJO_BRIDGE_URL (e.g. http://100.x.y.z:8787 for Fold8 over Tailscale).
const BASE = (import.meta.env.VITE_ROJO_BRIDGE_URL || "http://127.0.0.1:8787").replace(/\/$/, "");

async function req(path, opts = {}, timeoutMs = 8000) {
  const ctl = new AbortController();
  const t = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    const r = await fetch(BASE + path, {
      ...opts,
      headers: { "Content-Type": "application/json", Accept: "application/json", ...(opts.headers || {}) },
      signal: ctl.signal,
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok && r.status !== 202) {
      throw Object.assign(new Error(body.detail || body.error || "HTTP " + r.status), { status: r.status, body });
    }
    return body;
  } finally {
    clearTimeout(t);
  }
}

export const bridgeUrl = BASE;
export const health = () => req("/health");
export const dispatch = (intent, payload = {}, opts = {}) =>
  req("/dispatch", { method: "POST", body: JSON.stringify({ intent, payload, origin: "bad_desktop", ...opts }) }, 120000);
export const render = (prompt, opts = {}) =>
  req("/render", { method: "POST", body: JSON.stringify({ prompt, ...opts }) }, 30000 + (opts.wait || 0) * 1000);
export const renderStatus = (jobId) => req("/render/" + encodeURIComponent(jobId));
export const queue = (status = "queued") => req("/api/swarm/queue?status=" + encodeURIComponent(status));
export const outputUrl = (p) => (p && p.startsWith("/") ? BASE + p : p);
