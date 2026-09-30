// Real transport: REST under /api + the /ws/events WebSocket.
// demo.js implements the same interface so the UI never knows which it has.
//
// Transport interface:
//   kind                      "live" | "demo"
//   now()                     ms epoch; the clock used for "5 min old" fades
//   get(path)                 JSON or null (404, network error, bad JSON → null)
//   send(method, path, body)  JSON or null (204); throws ApiError with .detail
//   connect({onOpen, onEvent, onClose})

export class ApiError extends Error {
  constructor(status, detail) {
    super(detail || `HTTP ${status}`);
    this.status = status;
    this.detail = detail || `Request failed (HTTP ${status}).`;
  }
}

// Per-launch token the server puts in index.html (server/security.py). Writes
// and the WebSocket need it. Absent when web/static is served on its own
// (demo previews); those never talk to a backend.
const TOKEN = document.querySelector('meta[name="sophist-token"]')?.content || "";

// fetch() that carries the token on writes. Everything that calls the API
// goes through this (or the transport below) so the token lives in one place.
export function apiFetch(path, init = {}) {
  const method = (init.method || "GET").toUpperCase();
  if (!TOKEN || method === "GET" || method === "HEAD") return fetch(path, init);
  const headers = new Headers(init.headers);
  headers.set("x-sophist-token", TOKEN);
  return fetch(path, { ...init, headers });
}

async function readDetail(r) {
  const text = await r.text().catch(() => "");
  try {
    const j = JSON.parse(text);
    if (typeof j.detail === "string") return j.detail;
    if (Array.isArray(j.detail) && j.detail[0]?.msg) return j.detail[0].msg;
  } catch { /* not JSON */ }
  return text.slice(0, 200) || `Request failed (HTTP ${r.status}).`;
}

// A restarted server has a new token (and maybe new code). A page left open
// across the restart would keep failing on its old token, so reload it.
async function reloadIfServerRestarted() {
  if (!TOKEN) return;
  try {
    const html = await (await fetch("/", { cache: "no-store" })).text();
    const now = html.match(/<meta name="sophist-token" content="([^"]+)"/)?.[1];
    if (now && now !== TOKEN) location.reload();
  } catch { /* server still down; the reconnect loop retries */ }
}

export function createLiveTransport() {
  let ws = null;
  let backoff = 800;
  let handlers = null;

  function open() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws/events?token=${encodeURIComponent(TOKEN)}`);
    ws.addEventListener("open", () => {
      backoff = 800;
      handlers.onOpen?.();
    });
    ws.addEventListener("message", (msg) => {
      let ev;
      try { ev = JSON.parse(msg.data); } catch { return; }
      if (ev && typeof ev.topic === "string") handlers.onEvent?.(ev.topic, ev.data || {});
    });
    ws.addEventListener("close", () => {
      handlers.onClose?.();
      reloadIfServerRestarted();
      setTimeout(open, backoff);
      backoff = Math.min(backoff * 2, 8000);
    });
    ws.addEventListener("error", () => {
      try { ws.close(); } catch { /* already closing */ }
    });
  }

  return {
    kind: "live",
    now: () => Date.now(),
    async get(path) {
      try {
        const r = await apiFetch(path, { headers: { accept: "application/json" } });
        if (!r.ok) return null;
        return await r.json();
      } catch {
        return null;
      }
    },
    async send(method, path, body) {
      let r;
      try {
        r = await apiFetch(path, {
          method,
          headers: { "content-type": "application/json" },
          body: body === undefined ? undefined : JSON.stringify(body),
        });
      } catch {
        throw new ApiError(0, "Can't reach Sophist. Is `sophist start` still running?");
      }
      if (!r.ok) throw new ApiError(r.status, await readDetail(r));
      if (r.status === 204) return null;
      const text = await r.text();
      if (!text) return null;
      try { return JSON.parse(text); } catch { return null; }
    },
    connect(h) {
      handlers = h;
      open();
    },
  };
}
