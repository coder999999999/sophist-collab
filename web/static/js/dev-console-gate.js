// Dev console Gate tab (WP11): every Jev gate decision with the scores
// behind it — mode, beat break, per-term / per-claim lookup scores, play
// scores — and what the fast lane did (skipped, text call, fallback).
// Payload: `brain.gate` in docs/sidekick-contract.md.

import { addEventHandler } from "./dev-console-tabs.js?v=9";
import { beatReason, gateHeadline, gateScores, gateStats } from "./logic/gate-trace.js";

const MAX_ROWS = 100;

let rows = [];           // oldest first, like the server's ring
let listEl = null;
let statsEl = null;
let hideSkipped = false;
const open = new Set(); // ts of expanded rows, kept across re-renders

export async function initGateTab() {
  const pane = document.querySelector('.devconsole-pane[data-pane="gate"]');
  if (!pane) return;

  pane.innerHTML = `
    <div class="devconsole-toolbar">
      <button class="devconsole-btn" id="gate-refresh">refresh</button>
      <label class="gate-toggle"><input type="checkbox" id="gate-hide-skipped" /> hide skipped</label>
      <span class="devconsole-hint" id="gate-stats"></span>
    </div>
    <div class="gate-list" id="gate-rows"></div>
  `;
  listEl = pane.querySelector("#gate-rows");
  statsEl = pane.querySelector("#gate-stats");
  pane.querySelector("#gate-refresh").addEventListener("click", load);
  pane.querySelector("#gate-hide-skipped").addEventListener("change", (e) => {
    hideSkipped = e.target.checked;
    render();
  });
  listEl.addEventListener("toggle", (e) => {
    const ts = e.target?.dataset?.ts;
    if (!ts) return;
    if (e.target.open) open.add(ts);
    else open.delete(ts);
  }, true);

  addEventHandler("brain.gate", (data) => {
    rows.push(data);
    if (rows.length > MAX_ROWS) rows.shift();
    render();
  });

  await load();
}

async function load() {
  try {
    const r = await fetch("/api/brain/gate?limit=100");
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    rows = (await r.json()).decisions || [];
  } catch (err) {
    console.warn("Gate tab: could not load /api/brain/gate", err);
  }
  render();
}

function render() {
  if (!listEl) return;
  const s = gateStats(rows);
  statsEl.textContent = s.calls
    ? `${s.calls} calls · ${Math.round(s.skipRate * 100)}% skipped · ${s.text} text · ${s.fallback} failed` +
      (s.p50 != null ? ` · p50 ${s.p50} ms` : "")
    : "";
  const shown = rows.filter((r) => !(hideSkipped && r.outcome === "skipped")).reverse();
  if (!shown.length) {
    listEl.innerHTML = `<p class="devconsole-empty">${
      rows.length ? "every gate call so far was skipped" : "no gate calls yet · turn on the Jev gate in Settings → Models, then start capture"
    }</p>`;
    return;
  }
  listEl.innerHTML = shown.map(rowHtml).join("");
}

function rowHtml(row) {
  const h = gateHeadline(row);
  const time = row.ts ? new Date(row.ts).toLocaleTimeString("en-US", { hour12: false }) : "";
  const ms = typeof row.total_ms === "number" ? `${row.total_ms} ms` : "";
  const wrote = h.wrote.length ? `wrote ${h.wrote.join(" + ")}` : "";
  return `
    <details class="gate-row outcome-${esc(h.outcome)}" data-ts="${esc(row.ts || "")}"${open.has(row.ts) ? " open" : ""}>
      <summary>
        <span class="gate-ts">${esc(time)}</span>
        <span class="gate-outcome">${esc(h.label)}</span>
        ${h.error ? `<span class="gate-error">${esc(h.error)}</span>` : ""}
        ${h.bits.map((b) => `<span class="gate-bit">${esc(b)}</span>`).join("")}
        <span class="gate-meta">${esc([wrote, ms].filter(Boolean).join(" · "))}</span>
      </summary>
      ${detailHtml(row)}
    </details>`;
}

function detailHtml(row) {
  const parts = [];
  const lines = row.new_lines || [];
  if (lines.length) {
    parts.push(`<div class="gate-lines">${lines
      .map((l) => `<div><span class="gate-id">${esc(l.id)}</span> <span class="llm-speaker">${esc(l.speaker)}${l.is_user ? " (you)" : ""}:</span> ${esc(l.text)}</div>`)
      .join("")}</div>`);
  }
  if (row.beat_break) {
    parts.push(`<div class="gate-note">beat break ${num(row.beat_break.score)} vs ${num(row.beat_break.threshold)} — ${esc(beatReason(row.beat_break))}</div>`);
  }
  if (row.mode) {
    const applied = row.mode_applied && row.mode_applied !== row.mode.choice ? ` (kept ${esc(row.mode_applied)}: not confident enough to switch)` : "";
    parts.push(`<div class="gate-note">mode ${esc(row.mode.choice)} at ${num(row.mode.confidence)}${applied}</div>`);
  }
  const scores = gateScores(row);
  if (scores.length) {
    parts.push(`<table class="devconsole-table gate-scores"><thead><tr><th>question</th><th>line</th><th>score</th><th></th><th>result</th></tr></thead><tbody>${scores
      .map((s) => `<tr class="${s.passed ? "gate-pass" : ""}">
        <td>${esc(s.group)} · ${esc(s.label)}</td>
        <td>${esc(s.line_id)}</td>
        <td>${num(s.score)} <span class="gate-thr">/ ${num(s.threshold)}</span></td>
        <td><span class="gate-bar"><span style="width:${Math.round(Math.max(0, Math.min(1, s.score)) * 100)}%"></span><i style="left:${Math.round((s.threshold ?? 0) * 100)}%"></i></span></td>
        <td>${s.passed ? "yes" : esc(s.note || "no")}</td>
      </tr>`)
      .join("")}</tbody></table>`);
  } else if (row.ok !== false) {
    parts.push(`<div class="gate-note">no lookup or play questions this round</div>`);
  }
  if (row.source) parts.push(`<div class="gate-note">lookup source choice: ${esc(row.source)}</div>`);
  if (row.questions != null) parts.push(`<div class="gate-note gate-faint">${row.questions} questions · ${esc(row.model || "")}${row.cost_usd ? ` · $${row.cost_usd.toFixed(6)}` : ""}</div>`);
  return `<div class="gate-detail">${parts.join("")}</div>`;
}

function num(n) {
  return typeof n === "number" ? n.toFixed(2) : "–";
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
