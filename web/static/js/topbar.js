// Topbar: cost·latency meter (+ ledger popover), cloud warning chip, live
// dot, Start/Stop — plus the mode chip (+ override popover), which lives in
// the recap block but is wired here.

import { $, h, fmtClock, fmtMs, fmtUsd, fmtUsdPrecise, shortModel, openPopover, togglePopover, toast, tsMs } from "./dom.js";
import { cloudProviders, laneWords } from "./capture.js";
import { MODE_HINT, MODE_LABEL, MODE_WORDS, TONES, TONE_HINT, TONE_LABEL, effectiveMode, effectiveTone } from "./modes.js";
import { presenceFrom } from "./logic/presence.js";
import { nextPending, startButtonState } from "./logic/startbtn.js";

export function initTopbar(ctx) {
  const { store, transport } = ctx;
  const modeChip = $("mode-chip");
  const modeLabel = $("mode-label");
  const modePop = $("mode-pop");
  const meter = $("meter");
  const ledgerPop = $("ledger-pop");
  const cloudChip = $("cloud-chip");
  const startBtn = $("start-btn");

  // ── Mode + tone chips ─────────────────────────────────────────────────────
  // Both are the same control: a word in the recap meta line that shows
  // what was detected, and a popover of radios (Auto + the fixed set) to
  // pin one. Tap the chip, pick, done. Not in the settings dialog.

  function chipPicker({ chip, label, pop, name, title, goalKey, options, wordFor, labelFor, effective, detected }) {
    function render() {
      const e = effective(store);
      const text = labelFor(e.value);
      label.textContent = wordFor(e.value);
      const short = name[0].toUpperCase() + name.slice(1);
      chip.setAttribute("aria-label", `${short}: ${text}${e.manual ? " (set by you)" : ""}. Change ${name}`);
      chip.title = `${text}${e.manual ? " · set by you" : ""}`;
      if (!pop.hidden) sync();
    }

    function build() {
      const fs = h("fieldset", { class: "mode-list" }, h("legend", { class: "pop-title", text: title }));
      const all = [["auto", "Auto", "Detect it from the conversation."], ...options];
      for (const [value, optLabel, hint] of all) {
        const input = h("input", { type: "radio", name, value, id: `${name}-${value}` });
        const lab = h("label", { class: "mode-opt", for: `${name}-${value}` }, input,
          h("span", { class: "mode-opt-text" }, h("span", { class: "mode-opt-label", text: optLabel }), h("span", { class: "mode-opt-hint", text: hint })));
        input.addEventListener("change", () => set(value === "auto" ? null : value));
        // A pointer pick closes the popover; arrow keys just move the choice.
        lab.addEventListener("pointerup", () => setTimeout(() => togglePopover(pop, chip), 140));
        fs.append(lab);
      }
      pop.replaceChildren(fs, h("p", { class: "pop-foot", id: `${name}-detected` }));
    }

    function sync() {
      const value = store.goal?.[goalKey] || "auto";
      const input = pop.querySelector(`input[value="${value}"]`);
      if (input) input.checked = true;
      const det = $(`${name}-detected`);
      if (det) det.textContent = detected(store.topic);
    }

    async function set(value) {
      const before = store.goal[goalKey] ?? null;
      store.goal = { ...store.goal, [goalKey]: value };
      render();
      try {
        const g = await transport.send("PUT", "/api/collab/goal", { [goalKey]: value });
        if (g) store.goal = { ...store.goal, ...g };
        render();
      } catch (err) {
        store.goal = { ...store.goal, [goalKey]: before };
        render();
        toast(`Couldn't change ${name}: ${err.detail || err.message}`, { kind: "error", timeout: 8000 });
      }
    }

    chip.addEventListener("click", () => {
      if (pop.hidden) {
        build();
        sync();
        openPopover(pop, chip, { focus: false });
        pop.querySelector("input:checked")?.focus({ preventScroll: true });
      } else {
        togglePopover(pop, chip);
      }
    });
    return render;
  }

  const renderModeChip = chipPicker({
    chip: modeChip, label: modeLabel, pop: modePop, name: "mode", title: "Conversation mode", goalKey: "mode_override",
    options: Object.keys(MODE_HINT).map((k) => [k, MODE_LABEL[k], MODE_HINT[k]]),
    wordFor: (m) => MODE_WORDS[m] || MODE_LABEL[m] || m,
    labelFor: (m) => MODE_LABEL[m] || m,
    effective: (s) => { const m = effectiveMode(s); return { value: m.mode, manual: m.manual }; },
    detected: (t) => t && t.mode_source !== "user" ? `Detected: ${MODE_LABEL[t.mode] || t.mode} (${(t.mode_confidence ?? 0).toFixed(2)})` : "Detection runs every few seconds while listening.",
  });

  const renderToneChip = chipPicker({
    chip: $("tone-chip"), label: $("tone-label"), pop: $("tone-pop"), name: "tone", title: "Tone", goalKey: "tone_override",
    options: TONES.map((k) => [k, TONE_LABEL[k], TONE_HINT[k]]),
    wordFor: (t) => TONE_LABEL[t] || t,
    labelFor: (t) => TONE_LABEL[t] || t,
    effective: (s) => { const t = effectiveTone(s); return { value: t.tone, manual: t.manual }; },
    detected: (t) => t && t.tone_source !== "user" && t.tone ? `Detected: ${TONE_LABEL[t.tone] || t.tone} (${(t.tone_confidence ?? 0).toFixed(2)})` : "Read from how people are talking, every few seconds.",
  });

  function renderMode() {
    renderModeChip();
    renderToneChip();
  }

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
      const long = fmtUsd(L.cost);
      const short = long;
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
    const names = ["fast", "deep"];
    if (s?.jev?.enabled || L.lanes.gate) names.push("gate");
    for (const name of names) {
      const lane = L.lanes[name] || {};
      const own = name === "gate" ? { provider: "typesafe", model: s?.jev?.model } : s?.[name];
      const provider = lane.provider || own?.provider || "—";
      const model = lane.model || own?.model || "";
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
    const text = `Cloud: ${groups.map((g) => `${g.provider} (${g.lanes.join(", ")})`).join(", ")}`;
    $("cloud-text").textContent = "";
    cloudChip.title = text;
    cloudChip.setAttribute("aria-label", `${text}. Transcript text leaves this PC. Open settings`);
  }
  cloudChip.addEventListener("click", () => ctx.settings.open("models"));

  // ── Live + Start/Stop ─────────────────────────────────────────────────────

  let pending = null;
  function renderLive() {
    pending = nextPending(pending, { busy: ctx.capture?.isBusy?.() || false, listening: store.isListening });
    const s = startButtonState({
      listening: store.isListening,
      pending,
      reconnecting: store.connection === "closed",
    });
    $("start-label").textContent = s.label;
    startBtn.classList.toggle("is-live", s.live);
    startBtn.disabled = s.disabled;
    startBtn.setAttribute("aria-label", s.aria);
    document.body.classList.toggle("is-live", store.isListening);
  }
  startBtn.addEventListener("click", () => ctx.capture.toggle());

  // ── Presence ──────────────────────────────────────────────────────────────

  const presenceEl = $("presence");
  const RECENT_MS = 10 * 60 * 1000;

  function colorFor(name) {
    for (let i = store.utterances.length - 1; i >= 0; i--) {
      const u = store.utterances[i];
      if (store.speakerName(u) === name) return store.speakerColor(u.speaker_label, u.is_user);
    }
    return null;
  }

  function renderPresence() {
    const now = transport.now();
    const recent = store.utterances
      .filter((u) => !u.is_user && now - tsMs(u.timestamp) < RECENT_MS)
      .map((u) => ({ name: store.speakerName(u) }));
    const d = ctx.discord?.state();
    const { people, listening } = presenceFrom({ members: d?.connected ? d.members : null, recent });
    const avatars = people.map((p) => {
      const fg = colorFor(p.name);
      const el = h("span", { class: p.speaking ? "avatar speaking" : "avatar", title: p.speaking ? `${p.name} (talking)` : p.name, text: (p.name[0] || "?").toUpperCase() });
      if (fg) {
        el.style.color = fg;
        el.style.background = fg.replace(/\)$/, "-tint)");
      }
      if (p.avatar) {
        // The letter stays underneath: a broken or slow image shows it.
        const img = h("img", { src: p.avatar, alt: "", loading: "lazy", referrerpolicy: "no-referrer" });
        img.addEventListener("error", () => img.remove());
        el.append(img);
      }
      return el;
    });
    // replaceChildren() would print a null child as the text "null".
    presenceEl.replaceChildren(
      h("span", { class: "avatars", "aria-hidden": "true" }, ...avatars),
      ...(listening ? [h("span", { class: "presence-more", text: `+${listening} listening` })] : []));
    presenceEl.setAttribute("aria-label", `In the call: ${people.map((p) => p.name + (p.speaking ? " (talking)" : "")).join(", ")}${listening ? `, ${listening} more listening` : ""}`);
    presenceEl.hidden = people.length === 0;
  }
  store.on("utterance", renderPresence);
  store.on("reset", renderPresence);
  store.on("speaker", renderPresence);
  store.on("presence", renderPresence);

  // ── Wiring ────────────────────────────────────────────────────────────────

  store.on("reset", () => { renderMode(); renderMeter(); renderCloud(); renderLive(); });
  store.on("topic", renderMode);
  store.on("goal", renderMode);
  store.on("ledger", renderMeter);
  store.on("settings", () => { renderCloud(); if (!ledgerPop.hidden) renderLedger(); });
  store.on("capture", renderLive);
  store.on("connection", renderLive);
  store.on("ui", renderLive);

  renderMode();
  renderMeter();
  renderLive();
}
