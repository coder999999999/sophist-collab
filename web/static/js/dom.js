// Small DOM + formatting helpers shared by every UI module.
// No framework: `h()` builds elements, `icon()` returns inline stroke SVG.

export const $ = (id) => document.getElementById(id);

export function h(tag, props, ...children) {
  const el = document.createElement(tag);
  if (props) {
    for (const [k, v] of Object.entries(props)) {
      if (v == null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k === "dataset") Object.assign(el.dataset, v);
      else if (k === "style") el.style.cssText = v;
      else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2).toLowerCase(), v);
      else if (v === true) el.setAttribute(k, "");
      else el.setAttribute(k, String(v));
    }
  }
  for (const c of children.flat()) {
    if (c == null || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

// ── Icons (24px viewBox, stroke = currentColor) ─────────────────────────────

const PATHS = {
  brand: '<path d="M12 2.5 21.5 12 12 21.5 2.5 12z"/><path d="M12 8 16 12 12 16 8 12z"/>',
  chevronDown: '<path d="M6 9l6 6 6-6"/>',
  chevronUp: '<path d="M18 15l-6-6-6 6"/>',
  gear: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>',
  star: '<path d="M12 3l2.8 5.7 6.2.9-4.5 4.4 1.1 6.2L12 17.3 6.4 20.2l1.1-6.2L3 9.6l6.2-.9L12 3z"/>',
  x: '<path d="M18 6 6 18M6 6l12 12"/>',
  external: '<path d="M14 4h6v6"/><path d="M20 4 10 14"/><path d="M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>',
  copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a1 1 0 0 1 1-1h9"/>',
  expand: '<path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/>',
  terminal: '<path d="M4 17l6-5-6-5"/><path d="M12 19h8"/>',
  arrowDown: '<path d="M12 5v14M19 12l-7 7-7-7"/>',
  cloud: '<path d="M17.5 19H7a5 5 0 1 1 1.1-9.9A6 6 0 0 1 19.4 11 4 4 0 0 1 17.5 19z"/>',
  // live prizes (prizes.js)
  trophy: '<path d="M8 21h8M12 17v4M7 4h10v5a5 5 0 0 1-10 0z"/><path d="M17 5h3v2a3 3 0 0 1-3 3M7 5H4v2a3 3 0 0 0 3 3"/>',
  messages: '<path d="M21 14l-3-3h-7a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h9a1 1 0 0 1 1 1v10"/><path d="M14 15v2a1 1 0 0 1-1 1H6l-3 3V11a1 1 0 0 1 1-1h2"/>',
  mic: '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/>',
  flag: '<path d="M5 21V4M5 4h11l-2 4 2 4H5"/>',
  question: '<circle cx="12" cy="12" r="9"/><path d="M9.5 9a2.5 2.5 0 1 1 3.5 2.3c-.7.3-1 .9-1 1.7M12 17h.01"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/>',
  sparkles: '<path d="M16 18a2 2 0 0 1 2 2 2 2 0 0 1 2-2 2 2 0 0 1-2-2 2 2 0 0 1-2 2zM16 6a2 2 0 0 1 2 2 2 2 0 0 1 2-2 2 2 0 0 1-2-2 2 2 0 0 1-2 2zM9 18a6 6 0 0 1 6-6 6 6 0 0 1-6-6 6 6 0 0 1-6 6 6 6 0 0 1 6 6z"/>',
  snowflake: '<path d="M12 3v18M4.2 7.5l15.6 9M4.2 16.5l15.6-9M10 4.5l2 2 2-2M10 19.5l2-2 2 2M4.6 10.2l2.7-.7-.7-2.7M19.4 13.8l-2.7.7.7 2.7M6.6 16.9l.7-2.7-2.7-.7M17.4 7.1l-.7 2.7 2.7.7"/>',
  hash: '<path d="M5 9h14M5 15h14M10 4 8 20M16 4l-2 16"/>',
  quote: '<path d="M7 7h4v4c0 3-1.5 5-4 6M14 7h4v4c0 3-1.5 5-4 6"/>',
};

export function icon(name, size = 16, extraClass = "") {
  const span = document.createElement("span");
  span.className = `icon ${extraClass}`.trim();
  span.setAttribute("aria-hidden", "true");
  span.innerHTML = `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" focusable="false">${PATHS[name] || ""}</svg>`;
  return span;
}

// ── Formatting ──────────────────────────────────────────────────────────────

export function tsMs(iso) {
  if (!iso) return NaN;
  return Date.parse(iso);
}

export function fmtClock(iso, withSeconds = false) {
  const t = tsMs(iso);
  if (Number.isNaN(t)) return "";
  const opts = { hour: "2-digit", minute: "2-digit", hour12: false };
  if (withSeconds) opts.second = "2-digit";
  return new Date(t).toLocaleTimeString([], opts);
}

export function fmtMs(ms) {
  if (ms == null || Number.isNaN(ms)) return "—";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

export function fmtUsd(x) {
  if (x == null) return "—";
  if (x === 0) return "$0.00";
  if (x < 0.01) return "<$0.01";
  return `$${x.toFixed(2)}`;
}

export function fmtUsdPrecise(x) {
  if (x == null) return "—";
  if (x === 0) return "$0";
  if (x < 0.01) return `$${x.toFixed(4)}`;
  return `$${x.toFixed(3)}`;
}

export function fmtAgo(ms) {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 60) return `${s}s`;
  const m = Math.round(s / 60);
  if (m < 60) return `${m} min`;
  return `${Math.floor(m / 60)} h ${m % 60} min`;
}

// "anthropic/claude-sonnet-5" → "claude-sonnet-5"; "qwen2.5:7b-instruct-q4_K_M" → "qwen2.5:7b"
export function shortModel(m) {
  if (!m) return "";
  let s = String(m).split("/").pop();
  const colon = s.indexOf(":");
  if (colon > 0) {
    const tag = s.slice(colon + 1).split("-")[0];
    s = `${s.slice(0, colon)}:${tag}`;
  }
  return s;
}

export function isUrl(s) {
  return typeof s === "string" && /^https?:\/\//i.test(s);
}

export function shortDomain(u) {
  try { return new URL(u).hostname.replace(/^www\./, ""); } catch { return "link"; }
}

export function shortPath(p) {
  const parts = String(p || "").replace(/\\/g, "/").split("/").filter(Boolean);
  return parts.slice(-2).join("/") || String(p || "");
}

export function snippet(text, n = 48) {
  const t = String(text || "").replace(/\s+/g, " ").trim();
  return t.length > n ? `${t.slice(0, n - 1).trimEnd()}…` : t;
}

export function prettySpeaker(label) {
  return String(label || "Unknown").replace(/^Speaker_/, "Speaker ").replace(/_/g, " ");
}

export async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch { /* fall through to the legacy path */ }
  // Phones on the LAN are not a secure context; execCommand still works there.
  const ta = h("textarea", { style: "position:fixed;left:-9999px;top:0;opacity:0", "aria-hidden": "true" });
  ta.value = text;
  document.body.append(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { ok = false; }
  ta.remove();
  return ok;
}

export function storageGet(key, fallback = null) {
  try {
    const v = localStorage.getItem(key);
    return v == null ? fallback : JSON.parse(v);
  } catch { return fallback; }
}

export function storageSet(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* private mode: ignore */ }
}

export const phoneQuery = window.matchMedia("(max-width: 480px)");

// ── Popovers ────────────────────────────────────────────────────────────────
// One open at a time. Desktop: anchored under the trigger. Phone: bottom sheet.

let openPop = null;

export function isPopoverOpen() {
  return !!openPop;
}

export function openPopover(pop, anchor, { onClose, focus = true } = {}) {
  if (openPop && openPop.pop !== pop) closePopover({ returnFocus: false });
  pop.hidden = false;
  anchor?.setAttribute("aria-expanded", "true");
  openPop = { pop, anchor, onClose };
  positionPopover();
  if (focus) {
    const target = pop.querySelector("[data-autofocus]") || pop.querySelector("button:not([disabled]), input:not([disabled]), select, textarea, a[href]");
    target?.focus({ preventScroll: true });
  }
}

export function closePopover({ returnFocus = true } = {}) {
  if (!openPop) return;
  const { pop, anchor, onClose } = openPop;
  openPop = null;
  pop.hidden = true;
  anchor?.setAttribute("aria-expanded", "false");
  if (returnFocus && pop.contains(document.activeElement)) anchor?.focus({ preventScroll: true });
  onClose?.();
}

export function togglePopover(pop, anchor, opts) {
  if (openPop && openPop.pop === pop) closePopover();
  else openPopover(pop, anchor, opts);
}

export function positionPopover() {
  if (!openPop) return;
  const { pop, anchor } = openPop;
  if (phoneQuery.matches || !anchor) {
    pop.classList.add("sheet");
    pop.style.top = pop.style.left = "";
    return;
  }
  pop.classList.remove("sheet");
  const r = anchor.getBoundingClientRect();
  const w = pop.offsetWidth;
  const left = Math.max(12, Math.min(r.left, window.innerWidth - w - 12));
  pop.style.top = `${Math.round(r.bottom + 6)}px`;
  pop.style.left = `${Math.round(left)}px`;
}

document.addEventListener("pointerdown", (e) => {
  if (!openPop) return;
  const { pop, anchor } = openPop;
  if (pop.contains(e.target) || anchor?.contains(e.target)) return;
  closePopover({ returnFocus: false });
});
window.addEventListener("resize", positionPopover);

// ── Toasts ──────────────────────────────────────────────────────────────────

export function toast(message, { kind = "info", actionLabel, onAction, timeout = 4000 } = {}) {
  const host = $("toasts");
  if (!host) return;
  const el = h("div", { class: `toast toast-${kind}`, role: kind === "error" ? "alert" : "status" },
    h("span", { class: "toast-msg", text: message }));
  const dismiss = () => {
    el.classList.add("leaving");
    setTimeout(() => el.remove(), 180);
  };
  if (actionLabel && onAction) {
    el.append(h("button", { class: "toast-action", type: "button", onClick: () => { onAction(); dismiss(); } }, actionLabel));
  }
  const close = h("button", { class: "toast-close", type: "button", "aria-label": "Dismiss" }, icon("x", 14));
  close.addEventListener("click", dismiss);
  el.append(close);
  host.append(el);
  while (host.children.length > 3) host.firstElementChild.remove();
  if (timeout > 0) setTimeout(dismiss, timeout);
}
