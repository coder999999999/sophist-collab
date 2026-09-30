// Settings popover (gear next to the mode chip): goal, chattiness, audio
// source, and per-lane provider/model with the cloud consent checkbox.
// Everything that used to need YAML for day-to-day use lives here.
// Every control saves as soon as it changes; the server keeps goal,
// chattiness and model choices in config/settings.yaml across restarts.

import { $, h, icon, openPopover, togglePopover, toast, storageGet, storageSet } from "./dom.js";
import { THEME_KEY, applyTheme, normalizeTheme } from "./theme.js";
import { fillCallAudio, fillDeviceSelect } from "./capture.js";
import { parseCallAudio } from "./logic/apps.js";
import { toggleDevConsole } from "./dev-console.js?v=10";
import { WRAP_KEY } from "./logic/wrap.js";
import { COSTS_KEY, applyCosts } from "./logic/costs.js";
import { LIVE_STRIP_KEY } from "./logic/transcript.js";
import { jevPatch, jevSwitch } from "./logic/jev.js";

const LANES = [
  ["fast", "Fast lane", "Topic, mode and quick plays every few seconds."],
  ["deep", "Deep lane", "Look-ups, fact-checks, and anything you tap."],
];

export function initSettings(ctx) {
  const { store, transport } = ctx;
  const pop = $("settings-pop");
  const gear = $("settings-btn");
  let built = false;
  let dirty = false;
  const el = {};

  function build() {
    el.goal = h("input", { id: "set-goal", type: "text", maxlength: "200", autocomplete: "off", placeholder: "e.g. Get a safe plan for the migration agreed" });
    el.goalStatus = h("span", { class: "set-status", role: "status" });
    el.goal.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); saveGoal(); } });
    el.goal.addEventListener("change", saveGoal);

    const seg = h("div", { class: "segmented", role: "radiogroup", "aria-labelledby": "set-chat-label" });
    el.chat = {};
    for (const v of ["quiet", "normal", "chatty"]) {
      const input = h("input", { type: "radio", name: "chattiness", value: v, id: `chat-${v}` });
      input.addEventListener("change", () => saveChattiness(v));
      el.chat[v] = input;
      seg.append(input, h("label", { for: `chat-${v}`, text: v }));
    }

    const themeSeg = h("div", { class: "segmented", role: "radiogroup", "aria-labelledby": "set-theme-label" });
    el.theme = {};
    for (const [v, label] of [["system", "System"], ["light", "Light"], ["dark", "Dark"]]) {
      const input = h("input", { type: "radio", name: "theme", value: v, id: `theme-${v}` });
      input.addEventListener("change", () => {
        storageSet(THEME_KEY, v);
        applyTheme(v);
      });
      el.theme[v] = input;
      themeSeg.append(input, h("label", { for: `theme-${v}`, text: label }));
    }

    el.wrap = h("input", { type: "checkbox", id: "set-wrap" });
    el.wrap.addEventListener("change", () => {
      storageSet(WRAP_KEY, el.wrap.checked);
      ctx.wrap?.refresh();
      ctx.prizes?.refresh();
    });

    el.costs = h("input", { type: "checkbox", id: "set-costs" });
    el.costs.addEventListener("change", () => {
      storageSet(COSTS_KEY, el.costs.checked);
      applyCosts(el.costs.checked);
    });
    // Read when the next live line starts; no refresh needed.
    el.strip = h("input", { type: "checkbox", id: "set-strip" });
    el.strip.addEventListener("change", () => storageSet(LIVE_STRIP_KEY, el.strip.checked));

    el.loop = h("select", { id: "set-loop" });
    el.mic = h("select", { id: "set-mic" });
    el.loop.addEventListener("change", () => ctx.capture.setPrefs(parseCallAudio(el.loop.value)));
    el.mic.addEventListener("change", () => ctx.capture.setPrefs({ mic: el.mic.value === "" ? "none" : Number(el.mic.value) }));
    el.audioHint = h("p", { class: "set-hint" });

    el.lanes = {};
    const laneRows = [];
    for (const [lane, label, hint] of LANES) {
      const provider = h("select", { id: `set-${lane}-provider`, "aria-label": `${label} provider` });
      const listId = `set-${lane}-models`;
      const model = h("input", { id: `set-${lane}-model`, type: "text", list: listId, autocomplete: "off", spellcheck: "false", "aria-label": `${label} model` });
      const datalist = h("datalist", { id: listId });
      provider.addEventListener("change", () => {
        const prov = providerById(provider.value);
        fillModels(datalist, prov);
        if (prov && !prov.models?.includes(model.value)) model.value = prov.models?.[0] || "";
        saveModels();
      });
      model.addEventListener("input", markDirty);
      // Fires on a datalist pick, Enter, or leaving the field; not per key.
      model.addEventListener("change", saveModels);
      model.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); model.blur(); } });
      el.lanes[lane] = { provider, model, datalist };
      laneRows.push(h("div", { class: "lane-row" },
        h("div", { class: "lane-name" }, h("span", { text: label }), h("span", { class: "set-hint", text: hint })),
        h("div", { class: "lane-controls" }, provider, model, datalist)));
    }
    // One-tap presets. Per-hour costs are measured from recorded calls
    // (~430 fast rounds + ~40 deep calls an hour, see docs/cloud-costs.md).
    // OpenRouter reports the real billed cost, which the meter shows when
    // "Show costs and speed" is on.
    const PRESETS = [
      { id: "local", label: "Local", note: "Your GPU · $0 · can load the GPU during calls",
        fast: ["ollama", "llama3.1:8b-instruct-q4_K_M"], deep: ["ollama", "qwen2.5:14b-instruct-q4_K_M"] },
      { id: "cheap", label: "Cloud · fast & cheap", note: "OpenRouter · about $0.30/hour",
        fast: ["openrouter", "openai/gpt-oss-120b"], deep: ["openrouter", "google/gemini-3.5-flash"] },
      { id: "best", label: "Cloud · best", note: "OpenRouter · about $2/hour",
        fast: ["openrouter", "anthropic/claude-haiku-4.5"], deep: ["openrouter", "anthropic/claude-sonnet-5"] },
    ];
    el.presets = h("div", { class: "presets", role: "group", "aria-label": "Model presets" });
    el.presetButtons = PRESETS.map((pr) => {
      const b = h("button", { class: "preset", type: "button", "aria-pressed": "false" },
        h("span", { class: "preset-label", text: pr.label }),
        h("span", { class: "preset-note", text: pr.note }));
      b.addEventListener("click", () => {
        for (const lane of ["fast", "deep"]) {
          const [prov, model] = pr[lane];
          const row = el.lanes[lane];
          row.provider.value = prov;
          fillModels(row.datalist, providerById(prov));
          row.model.value = model;
        }
        saveModels();
      });
      el.presets.append(b);
      return { pr, b };
    });
    el.reasons = h("ul", { class: "set-reasons" });
    el.consent = h("input", { type: "checkbox", id: "set-consent" });
    el.consent.addEventListener("change", () => { fillJev(); saveModels(); });
    el.jev = h("input", { type: "checkbox", id: "set-jev" });
    el.jev.addEventListener("change", saveModels);
    el.jevNote = h("span", { class: "set-status" });
    el.jevRow = h("div", { class: "jev-row" },
      h("label", { class: "check", for: "set-jev" }, el.jev, h("span", { text: "Jev gate (TypeSafe, cloud)" })),
      h("p", { class: "set-hint", text: "A fast decision model checks each moment first; the fast lane only writes when something changed, is worth looking up, or is worth suggesting. Quieter and cheaper." }),
      el.jevNote);
    el.error = h("p", { class: "set-error", role: "alert", hidden: true });
    el.modelStatus = h("span", { class: "set-status", role: "status" });
    el.modelsBody = h("div", { class: "models-body" },
      el.presets, ...laneRows, el.reasons,
      h("label", { class: "check", for: "set-consent" }, el.consent, h("span", { text: "Send transcript text to cloud models" })),
      h("p", { class: "set-hint", text: "Audio never leaves this PC. With a cloud model on a lane, the recent transcript text is sent to that provider." }),
      el.jevRow,
      el.error,
      h("div", { class: "set-actions" },
        h("span", { class: "set-hint", text: "Changes save right away and stay after a restart." }),
        el.modelStatus));
    el.modelsMissing = h("p", { class: "set-hint", hidden: true, text: "Model settings need a newer Sophist backend (GET /api/brain/settings is missing). Edit config.yaml for now." });

    const close = h("button", { class: "icon-btn", type: "button", "aria-label": "Close settings" }, icon("x", 16));
    close.addEventListener("click", () => togglePopover(pop, gear));

    pop.replaceChildren(
      h("div", { class: "pop-head" }, h("h2", { class: "pop-title", id: "settings-title", text: "Settings" }), close),
      h("section", { class: "set-sec" },
        h("label", { class: "set-label", for: "set-goal" }, "Goal ", h("span", { class: "set-opt", text: "optional" })),
        el.goal,
        h("div", { class: "set-row" }, h("span", { class: "set-hint", text: "One line. Plays lean toward it." }), el.goalStatus)),
      h("section", { class: "set-sec" },
        h("span", { class: "set-label", id: "set-chat-label", text: "Chattiness" }),
        seg),
      h("section", { class: "set-sec" },
        h("span", { class: "set-label", id: "set-theme-label", text: "Appearance" }),
        themeSeg,
        h("label", { class: "check", for: "set-wrap" }, el.wrap, h("span", { text: "Prizes during the call and highlights at the end" })),
        h("label", { class: "check", for: "set-strip" }, el.strip, h("span", { text: "Type live words in a strip at the bottom, not in someone's turn" })),
        h("label", { class: "check", for: "set-costs" }, el.costs, h("span", { text: "Show costs and speed" }))),
      h("section", { class: "set-sec" },
        h("span", { class: "set-label", text: "Audio" }),
        h("label", { class: "set-field", for: "set-loop" }, h("span", { text: "What you hear" })), el.loop,
        h("label", { class: "set-field", for: "set-mic" }, h("span", { text: "Your microphone" })), el.mic,
        el.audioHint),
      h("section", { class: "set-sec" },
        h("span", { class: "set-label", text: "Models" }),
        el.modelsBody, el.modelsMissing),
      h("div", { class: "pop-foot set-foot" },
        h("button", { class: "btn btn-quiet", type: "button", onClick: () => { togglePopover(pop, gear); ctx.tray.open(); } }, "Pinned"),
        h("button", { class: "btn btn-quiet", type: "button", onClick: () => { togglePopover(pop, gear); toggleDevConsole(); } }, "Dev console"),
        h("a", { href: "stack.html", target: "_blank", rel: "noopener" }, "What's in the box")));
    built = true;
  }

  function providerById(id) {
    return (store.settings?.providers || []).find((p) => p.id === id) || null;
  }

  function fillModels(datalist, prov) {
    datalist.replaceChildren(...(prov?.models || []).map((m) => h("option", { value: m })));
  }

  // The form differs from the server: typing a model, a save in flight, or
  // a cloud pick waiting for consent. Server pushes don't overwrite it.
  function markDirty() {
    dirty = true;
    el.modelStatus.textContent = "";
    el.error.hidden = true;
  }

  // ── Fill from store ───────────────────────────────────────────────────────

  function fillGoal() {
    if (document.activeElement !== el.goal) el.goal.value = store.goal?.text || "";
    const c = store.goal?.chattiness || "normal";
    if (el.chat[c]) el.chat[c].checked = true;
    el.theme[normalizeTheme(storageGet(THEME_KEY))].checked = true;
    el.wrap.checked = storageGet(WRAP_KEY, true) !== false;
    el.costs.checked = storageGet(COSTS_KEY) === true;
    el.strip.checked = storageGet(LIVE_STRIP_KEY, true) !== false;
  }

  function fillAudio() {
    const p = ctx.capture.prefs();
    fillCallAudio(el.loop, store.devices, store.apps, { loopback: p.loopback, app: p.app });
    fillDeviceSelect(el.mic, store.devices, { loopback: false, value: p.mic });
    el.audioHint.textContent = store.isListening
      ? "Changes apply the next time you press Start."
      : store.devices?.length === 0 ? "No devices reported. Is the backend running?"
      : "A mic lets Sophist tell your lines apart and suggest things you could say."
        + (store.apps && !store.apps.supported && store.apps.reason ? ` ${store.apps.reason}` : "");
  }

  function fillModelsSection() {
    const s = store.settings;
    el.modelsBody.hidden = !s;
    el.modelsMissing.hidden = !!s;
    if (!s || dirty) return;
    for (const [lane] of LANES) {
      const { provider, model, datalist } = el.lanes[lane];
      provider.replaceChildren(...(s.providers || []).map((p) =>
        h("option", { value: p.id, disabled: !p.available && p.id !== s[lane]?.provider }, p.available ? p.label : `${p.label} (unavailable)`)));
      provider.value = s[lane]?.provider || "";
      model.value = s[lane]?.model || "";
      fillModels(datalist, providerById(provider.value));
    }
    for (const { pr, b } of el.presetButtons) {
      const needs = [pr.fast[0], pr.deep[0]].map(providerById);
      const blocked = needs.find((p) => !p || !p.available);
      b.disabled = !!blocked;
      b.title = blocked ? (blocked.reason || `${pr.fast[0]} is not available`) : "";
      const active = LANES.every(([lane]) => s[lane]?.provider === pr[lane][0] && s[lane]?.model === pr[lane][1]);
      b.setAttribute("aria-pressed", String(active));
    }
    const unavailable = (s.providers || []).filter((p) => !p.available && p.reason);
    el.reasons.replaceChildren(...unavailable.map((p) => h("li", {}, h("strong", { text: `${p.label}: ` }), p.reason)));
    el.reasons.hidden = unavailable.length === 0;
    el.consent.checked = !!s.cloud_transcript_consent;
    fillJev(true);
  }

  // `reset`: take the checkbox from the server state, not the form.
  function fillJev(reset = false) {
    const sw = jevSwitch(store.settings, el.consent.checked);
    const wasDisabled = el.jev.disabled;
    el.jevRow.hidden = !sw.shown;
    el.jev.disabled = sw.disabled;
    // Re-enabling (consent ticked again) restores the saved state.
    if (reset || sw.disabled || wasDisabled) el.jev.checked = sw.checked;
    el.jevNote.textContent = sw.note;
  }

  function fillAll() {
    if (!built) return;
    fillGoal();
    fillAudio();
    fillModelsSection();
  }

  // ── Saves ─────────────────────────────────────────────────────────────────

  function flash(statusEl, text) {
    statusEl.textContent = text;
    setTimeout(() => { if (statusEl.textContent === text) statusEl.textContent = ""; }, 2500);
  }

  async function putGoal(body, statusEl) {
    try {
      const g = await transport.send("PUT", "/api/collab/goal", body);
      store.goal = { ...store.goal, ...(g || body) };
      store.emit("goal");
      if (statusEl) flash(statusEl, "Saved");
    } catch (err) {
      toast(`Couldn't save: ${err.detail || err.message}`, { kind: "error", timeout: 8000 });
    }
  }

  function saveGoal() {
    const text = el.goal.value.trim();
    if (text === (store.goal?.text || "")) return;
    putGoal({ text }, el.goalStatus);
  }

  function saveChattiness(v) {
    if (v === store.goal?.chattiness) return;
    putGoal({ chattiness: v });
  }

  // Save whatever in the Models section differs from the server. One save
  // at a time; a change made while one is in flight is sent right after.
  let saving = false;
  let again = false;

  async function saveModels() {
    const s = store.settings;
    if (!s) return;
    markDirty();
    if (saving) { again = true; return; }
    const body = {};
    for (const [lane] of LANES) {
      const { provider, model } = el.lanes[lane];
      const next = { provider: provider.value, model: model.value.trim() };
      if (next.provider !== s[lane]?.provider || next.model !== s[lane]?.model) body[lane] = next;
    }
    if (el.consent.checked !== !!s.cloud_transcript_consent) body.cloud_transcript_consent = el.consent.checked;
    const jev = jevPatch(s, el.jev.checked, el.consent.checked);
    if (jev) body.jev = jev;
    if (!Object.keys(body).length) {
      dirty = false;
      fillModelsSection();
      return;
    }
    // A cloud pick waits for the consent tick rather than failing: the form
    // keeps the choice, and ticking the box saves both together.
    const cloudPick = LANES.some(([lane]) => body[lane] && providerById(body[lane].provider)?.cloud);
    if (cloudPick && !el.consent.checked) {
      el.consent.focus({ preventScroll: false });
      el.modelStatus.textContent = "Tick “Send transcript text to cloud models” to switch.";
      return;
    }
    if (LANES.some(([lane]) => body[lane] && !body[lane].model)) {
      el.modelStatus.textContent = "Type a model name to switch.";
      return;
    }
    saving = true;
    el.modelStatus.textContent = "Saving…";
    try {
      const next = await transport.send("PUT", "/api/brain/settings", body);
      if (next) {
        store.settings = next;
        store.emit("settings");
      }
      if (!again) {
        dirty = false;
        fillModelsSection();
        flash(el.modelStatus, "Saved");
      }
    } catch (err) {
      // Back to what's actually running, with the reason on screen.
      again = false;
      dirty = false;
      fillModelsSection();
      el.modelStatus.textContent = "";
      el.error.textContent = err.status === 404 ? "This Sophist backend can't change models yet." : err.detail || err.message;
      el.error.hidden = false;
    } finally {
      saving = false;
      if (again) {
        again = false;
        saveModels();
      }
    }
  }

  // ── Open / wiring ─────────────────────────────────────────────────────────

  function open(anchor = gear) {
    if (!built) build();
    dirty = false;
    el.error.hidden = true;
    fillAll();
    if (store.devices === null) ctx.capture.loadDevices();
    openPopover(pop, gear);
    if (anchor !== gear) el.lanes.fast.provider.focus({ preventScroll: true });
  }

  gear.addEventListener("click", () => {
    if (pop.hidden) open();
    else togglePopover(pop, gear);
  });

  store.on("goal", () => { if (built) fillGoal(); });
  store.on("devices", () => { if (built) fillAudio(); });
  store.on("capture", () => { if (built) fillAudio(); });
  store.on("settings", () => { if (built) fillModelsSection(); });
  store.on("reset", () => { if (built && !pop.hidden) fillAll(); });

  return { open };
}
