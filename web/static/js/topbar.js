// Topbar: mode chip (+ override popover), topic line, cost·latency meter
// (+ ledger popover), cloud warning chip, live dot, Start/Stop, compact toggle.

import { $, h, fmtClock, fmtMs, fmtUsd, fmtUsdPrecise, shortModel, openPopover, togglePopover, toast } from "./dom.js";
import { cloudProviders, laneWords } from "./capture.js";

export const MODE_LABEL = {
  unknown: "detecting",
  casual: "casual",
  debate: "debate",
  interview_candidate: "interview · you answer",
  interview_interviewer: "interview · you ask",
  meeting: "meeting",
  support: "support",
};
const MODE_HINT = {
  casual: "Banter. Very quiet; only names and references.",
  debate: "Claims and rebuttals. Evidence, counters, steelman.",
  interview_candidate: "You're answering. Scaffolds and questions to ask.",
  interview_interviewer: "You're asking. Follow-ups and inconsistencies.",
  meeting: "Agenda, decisions, tickets, names.",
  support: "Customer or account talk. Account facts, next steps.",
};

export function initTopbar(ctx) {
  const { store, transport } = ctx;
  const modeChip = $("mode-chip");
  const modeLabel = $("mode-label");
  const modeConf = $("mode-conf");
  const modePop = $("mode-pop");
  const topicBtn = $("topic-btn");
  const topicText = $("topic-text");
  const meter = $("meter");
  const ledgerPop = $("ledger-pop");
  const cloudChip = $("cloud-chip");
  const live = $("live");
  const liveLabel = $("live-label");
  const startBtn = $("start-btn");
  const compactBtn = $("compact-btn");

  // ── Mode ──────────────────────────────────────────────────────────────────

  function currentMode() {
    const override = store.goal?.mode_override || null;
    const t = store.topic;
    if (override) return { mode: override, manual: true, conf: 1 };
    if (t?.mode_source === "user") return { mode: t.mode, manual: true, conf: 1 };
    return { mode: t?.mode || "unknown", manual: false, conf: t?.mode_confidence ?? 0 };
  }

  function renderMode() {
    const m = currentMode();
    const label = MODE_LABEL[m.mode] || m.mode;
    modeLabel.textContent = label;
    const confText = m.manual ? "manual" : m.mode === "unknown" ? "" : m.conf.toFixed(2);
    modeConf.textContent = confText;
    modeConf.hidden = !confText;
    modeChip.style.setProperty("--conf", String(m.manual ? 1 : 0.35 + 0.65 * Math.max(0, Math.min(1, m.conf))));
    modeChip.setAttribute("aria-label", `Mode: ${label}${confText ? ` (${m.manual ? "set by you" : `confidence ${confText}`})` : ""}. Change mode`);
    modeChip.title = m.manual ? "You set this mode. Tap to change it or go back to Auto." : "Auto-detected register. Tap to override.";
    if (!modePop.hidden) syncModePop();
  }

  function buildModePop() {
    const fs = h("fieldset", { class: "mode-list" }, h("legend", { class: "pop-title", text: "Conversation mode" }));
    const options = [["auto", "Auto", "Detect it from the conversation."], ...Object.keys(MODE_HINT).map((k) => [k, MODE_LABEL[k], MODE_HINT[k]])];
    for (const [value, label, hint] of options) {
      const input = h("input", { type: "radio", name: "mode", value, id: `mode-${value}` });
      const lab = h("label", { class: "mode-opt", for: `mode-${value}` }, input,
        h("span", { class: "mode-opt-text" }, h("span", { class: "mode-opt-label", text: label }), h("span", { class: "mode-opt-hint", text: hint })));
      input.addEventListener("change", () => setMode(value === "auto" ? null : value));
      // A pointer pick closes the popover; arrow keys just move the choice.
      lab.addEventListener("pointerup", () => setTimeout(() => togglePopover(modePop, modeChip), 140));
      fs.append(lab);
    }
    modePop.replaceChildren(fs, h("p", { class: "pop-foot", id: "mode-detected" }));
  }

  function syncModePop() {
    const override = store.goal?.mode_override || null;
    const value = override || "auto";
    const input = modePop.querySelector(`input[value="${value}"]`);
    if (input) input.checked = true;
    const t = store.topic;
    const det = $("mode-detected");
    if (det) det.textContent = t && t.mode_source !== "user" ? `Detected: ${MODE_LABEL[t.mode] || t.mode} (${(t.mode_confidence ?? 0).toFixed(2)})` : "Detection runs every few seconds while listening.";
  }

  async function setMode(mode) {
    const before = store.goal.mode_override ?? null;
    store.goal = { ...store.goal, mode_override: mode };
    renderMode();
    try {
      const g = await transport.send("PUT", "/api/collab/goal", { mode_override: mode });
      if (g) store.goal = { ...store.goal, ...g };
      renderMode();
    } catch (err) {
      store.goal = { ...store.goal, mode_override: before };
      renderMode();
      toast(`Couldn't change mode: ${err.detail || err.message}`, { kind: "error", timeout: 8000 });
    }
  }

  modeChip.addEventListener("click", () => {
    if (modePop.hidden) {
      buildModePop();
      syncModePop();
      openPopover(modePop, modeChip, { focus: false });
      modePop.querySelector("input:checked")?.focus({ preventScroll: true });
    } else {
      togglePopover(modePop, modeChip);
    }
  });

  // ── Topic line ────────────────────────────────────────────────────────────

  let shownTopic = null;
  let fadeTimer = null;
  function renderTopic() {
    const t = store.topic?.topic || "";
    let text = t;
    let placeholder = false;
    if (!t) {
      placeholder = true;
      text = store.isListening ? "Listening… topic in ~15 s" : store.utterances.length ? "No topic yet" : "Not listening";
    }
    if (text === shownTopic) return;
    const first = shownTopic === null;
    shownTopic = text;
    const apply = () => {
      topicText.textContent = text;
      topicBtn.classList.toggle("placeholder", placeholder);
      topicBtn.title = placeholder ? "" : text;
      topicBtn.setAttribute("aria-label", placeholder ? text : `Topic: ${text}. Show full text`);
      topicText.classList.remove("fading");
    };
    clearTimeout(fadeTimer);
    if (first) apply();
    else {
      topicText.classList.add("fading");
      fadeTimer = setTimeout(apply, 160);
    }
  }
  topicBtn.addEventListener("click", () => {
    const on = !topicBtn.classList.contains("expanded");
    topicBtn.classList.toggle("expanded", on);
    topicBtn.setAttribute("aria-expanded", String(on));
  });

  // ── Meter + ledger ────────────────────────────────────────────────────────

  let meterQueued = false;
  function renderMeter() {
    if (meterQueued) return;
    meterQueued = true;
    requestAnimationFrame(() => {
      meterQueued = false;
      const L = store.ledger;
      const fast = L.lanes.fast || {};
      const deep = L.lanes.deep || {};
      const long = L.calls ? `${fmtUsd(L.cost)} · fast ${fmtMs(fast.p50)} · deep ${fmtMs(deep.p50)}` : "$0.00 · no calls yet";
      const short = L.calls ? `${fmtUsd(L.cost)} · ${fmtMs(fast.p50)}` : "$0.00";
      $("meter-long").textContent = long;
      $("meter-short").textContent = short;
      meter.setAttribute("aria-label", `Session cost ${fmtUsd(L.cost)}, fast lane median ${fmtMs(fast.p50)}, deep lane median ${fmtMs(deep.p50)}. Open the ledger`);
      if (!ledgerPop.hidden) renderLedger();
    });
  }

  function renderLedger() {
    const L = store.ledger;
    const s = store.settings;
    const rows = [];
    rows.push(h("div", { class: "pop-head" },
      h("h2", { class: "pop-title", text: "This session" }),
      h("span", { class: "ledger-total", text: `${L.calls} ${L.calls === 1 ? "call" : "calls"} · ${fmtUsdPrecise(L.cost)}` })));
    for (const name of ["fast", "deep"]) {
      const lane = L.lanes[name] || {};
      const provider = lane.provider || s?.[name]?.provider || "—";
      const model = lane.model || s?.[name]?.model || "";
      rows.push(h("div", { class: "ledger-lane" },
        h("span", { class: "ledger-lane-name", text: name }),
        h("span", { class: "ledger-model", text: `${provider}${model ? ` · ${shortModel(model)}` : ""}`, title: model }),
        h("span", { class: "ledger-stats", text: `${lane.calls || 0} calls · p50 ${fmtMs(lane.p50)} · p95 ${fmtMs(lane.p95)} · ${fmtUsdPrecise(lane.cost || 0)}` })));
    }
    for (const c of cloudProviders(s)) {
      rows.push(h("p", { class: "cloud-line", text: `Cloud: transcript text is sent to ${c.label} (${laneWords(c.lanes)}).` }));
    }
    const recent = L.recent.slice(-6).reverse();
    if (recent.length) {
      const list = h("ol", { class: "ledger-recent", "aria-label": "Most recent calls" });
      for (const c of recent) {
        list.append(h("li", { class: c.ok === false ? "err" : "" },
          h("span", { text: fmtClock(c.ts, true) }),
          h("span", { text: `${c.lane} · ${String(c.action || "").replace("_", "-")}` }),
          h("span", { text: c.ok === false ? (c.error || "failed") : fmtMs(c.total_ms) }),
          h("span", { text: fmtUsdPrecise(c.cost_usd || 0) })));
      }
      rows.push(list);
    } else {
      rows.push(h("p", { class: "pop-foot", text: "No model calls yet. They show up here with latency and cost." }));
    }
    ledgerPop.replaceChildren(...rows);
  }

  meter.addEventListener("click", () => {
    renderLedger();
    togglePopover(ledgerPop, meter, { focus: false });
  });

  function renderCloud() {
    const groups = cloudProviders(store.settings);
    cloudChip.hidden = groups.length === 0;
    if (!groups.length) return;
    const text = `cloud: ${groups.map((g) => `${g.provider} (${g.lanes.join(", ")})`).join(", ")}`;
    $("cloud-text").textContent = text;
    cloudChip.setAttribute("aria-label", `${text}. Transcript text leaves this PC. Open settings`);
  }
  cloudChip.addEventListener("click", () => ctx.settings.open(cloudChip));

  // ── Live + Start/Stop + compact ───────────────────────────────────────────

  function renderLive() {
    let state = store.isListening ? "live" : "stopped";
    if (store.connection === "closed") state = "reconnecting";
    live.dataset.state = state;
    liveLabel.textContent = state;
    const busy = ctx.capture?.isBusy?.() || false;
    startBtn.textContent = store.isListening ? "Stop" : "Start";
    startBtn.classList.toggle("btn-primary", !store.isListening);
    startBtn.disabled = busy || store.connection === "closed";
    startBtn.setAttribute("aria-label", store.isListening ? "Stop listening" : "Start listening");
    document.body.classList.toggle("is-live", store.isListening);
  }
  startBtn.addEventListener("click", () => ctx.capture.toggle());

  function renderCompact() {
    const on = document.body.classList.contains("compact");
    compactBtn.setAttribute("aria-pressed", String(on));
    compactBtn.setAttribute("aria-label", on ? "Leave compact overlay" : "Compact overlay");
    compactBtn.title = on ? "Back to the full view" : "Compact overlay for a narrow always-on-top window";
  }
  compactBtn.addEventListener("click", () => ctx.setCompact(!document.body.classList.contains("compact")));

  // ── Wiring ────────────────────────────────────────────────────────────────

  store.on("reset", () => { renderMode(); renderTopic(); renderMeter(); renderCloud(); renderLive(); });
  store.on("topic", () => { renderMode(); renderTopic(); });
  store.on("goal", renderMode);
  store.on("ledger", renderMeter);
  store.on("settings", () => { renderCloud(); if (!ledgerPop.hidden) renderLedger(); });
  store.on("capture", () => { renderLive(); renderTopic(); });
  store.on("connection", renderLive);
  store.on("ui", renderLive);
  store.on("utterance", renderTopic);

  renderMode();
  renderTopic();
  renderMeter();
  renderLive();
  renderCompact();

  return { renderCompact };
}
