// Settings dialog (gear in the top bar). A section list on the left
// (Conversation, Audio, Models, Lookups, Keys, Privacy, Display, Advanced)
// and one section at a
// time on the right. Every control saves as soon as it changes: goal,
// chattiness and model choices go to the server, which keeps them in
// config/settings.yaml across restarts; audio and display choices are
// kept in this browser.

import { $, h, icon, closePopover, isPopoverOpen, toast, storageGet, storageSet } from "./dom.js";
import { THEME_KEY, applyTheme, normalizeTheme } from "./theme.js";
import { cloudProviders, copyHeadsUp, fillCallAudio, fillDeviceSelect, laneWords } from "./capture.js";
import { parseCallAudio } from "./logic/apps.js";
import { toggleDevConsole } from "./dev-console.js?v=10";
import { WRAP_KEY } from "./logic/wrap.js";
import { COSTS_KEY, applyCosts } from "./logic/costs.js";
import { LIVE_STRIP_KEY } from "./logic/transcript.js";
import { jevPatch, jevSwitch } from "./logic/jev.js";
import { SECTIONS, SECTION_KEY, normalizeSection, sectionForKey } from "./logic/settings-nav.js";
import { LEVEL_HINT, LEVEL_OPTIONS } from "./logic/linetags.js";

const LANES = [
  ["fast", "Fast lane", "Topic, mode and quick plays every few seconds."],
  ["deep", "Deep lane", "Look-ups, fact-checks, and anything you tap."],
];

const CHATTINESS = [
  ["quiet", "Quiet"],
  ["normal", "Normal"],
  ["chatty", "Chatty"],
];

export function initSettings(ctx) {
  const { store, transport } = ctx;
  const dlg = $("settings-dlg");
  const gear = $("settings-btn");
  let built = false;
  let dirty = false;
  let current = normalizeSection(storageGet(SECTION_KEY));
  const el = {};
  const tabs = {};
  const panels = {};

  // ── Building blocks ───────────────────────────────────────────────────────
  // One pattern per kind of control, so every section reads the same way.

  // A field with its label above: text inputs, selects, segmented groups.
  function field(label, control, { forId, labelId, hint, optional, status } = {}) {
    const head = forId
      ? h("label", { class: "set-label", for: forId }, label, optional ? h("span", { class: "set-opt", text: " optional" }) : null)
      : h("span", { class: "set-label", id: labelId, text: label });
    return h("div", { class: "set-field-block" }, head, control,
      hint || status ? h("div", { class: "set-row" }, h("span", { class: "set-hint", text: hint || "" }), status) : null);
  }

  // An on/off setting: label and one-line description, switch on the right.
  function toggle(id, label, hint, onChange) {
    const input = h("input", { type: "checkbox", role: "switch", class: "switch", id });
    input.addEventListener("change", () => onChange(input.checked));
    const item = h("div", { class: "set-item" },
      h("div", { class: "set-item-text" },
        h("label", { class: "set-item-label", for: id, text: label }),
        hint ? h("p", { class: "set-hint", text: hint }) : null),
      input);
    return { input, item };
  }

  // A row with a label and description, and a button or link on the right.
  function actionItem(label, hint, control) {
    return h("div", { class: "set-item" },
      h("div", { class: "set-item-text" },
        h("span", { class: "set-item-label", text: label }),
        typeof hint === "string" ? h("p", { class: "set-hint", text: hint }) : hint),
      control);
  }

  function segmented(name, options, labelId, onChange) {
    const group = h("div", { class: "segmented", role: "radiogroup", "aria-labelledby": labelId });
    const inputs = {};
    for (const [value, label] of options) {
      const input = h("input", { type: "radio", name, value, id: `${name}-${value}` });
      input.addEventListener("change", () => onChange(value));
      inputs[value] = input;
      group.append(input, h("label", { for: `${name}-${value}`, text: label }));
    }
    return { group, inputs };
  }

  function panel(id, intro, ...children) {
    const sec = SECTIONS.find((s) => s.id === id);
    const p = h("section", { class: "set-panel", id: `set-panel-${id}`, role: "tabpanel", "aria-labelledby": `set-tab-${id}`, hidden: true },
      h("h3", { class: "set-panel-title", text: sec.label }),
      intro ? h("p", { class: "set-hint set-intro", text: intro }) : null,
      ...children);
    panels[id] = p;
    return p;
  }

  // ── Build ─────────────────────────────────────────────────────────────────

  function build() {
    // Conversation
    el.goal = h("input", { id: "set-goal", type: "text", maxlength: "200", autocomplete: "off", placeholder: "e.g. Get a safe plan for the migration agreed" });
    el.goalStatus = h("span", { class: "set-status", role: "status" });
    el.goal.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); saveGoal(); } });
    el.goal.addEventListener("change", saveGoal);
    el.chatStatus = h("span", { class: "set-status", role: "status" });
    const chat = segmented("chattiness", CHATTINESS, "set-chat-label", saveChattiness);
    el.chat = chat.inputs;
    // Line tags: shown only when the server has the feature (linetags.js).
    el.tagsStatus = h("span", { class: "set-status", role: "status" });
    const tags = segmented("linetags", LEVEL_OPTIONS, "set-tags-label", saveLineTags);
    el.tags = tags.inputs;
    el.tagsField = field("Line tags", tags.group, { labelId: "set-tags-label", hint: LEVEL_HINT.off, status: el.tagsStatus });
    el.tagsHint = el.tagsField.querySelector(".set-hint");
    el.tagsField.hidden = true;

    // Audio
    el.loop = h("select", { id: "set-loop" });
    el.mic = h("select", { id: "set-mic" });
    el.loop.addEventListener("change", () => ctx.capture.setPrefs(parseCallAudio(el.loop.value)));
    el.mic.addEventListener("change", () => ctx.capture.setPrefs({ mic: el.mic.value === "" ? "none" : Number(el.mic.value) }));
    el.audioHint = h("p", { class: "set-hint" });

    // Models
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
        h("div", { class: "lane-name" }, h("span", { class: "set-label", text: label }), h("span", { class: "set-hint", text: hint })),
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
    // Consent stays a checkbox: it's a statement you agree to, not a mode.
    el.consent = h("input", { type: "checkbox", id: "set-consent" });
    el.consent.addEventListener("change", () => { fillJev(); saveModels(); });
    const jev = toggle("set-jev", "Jev gate (TypeSafe, cloud)",
      "A fast decision model checks each moment first; the fast lane only writes when something changed, is worth looking up, or is worth suggesting. Quieter and cheaper.",
      () => saveModels());
    el.jev = jev.input;
    el.jevNote = h("span", { class: "set-status set-status-note" });
    el.jevRow = h("div", { class: "jev-row" }, jev.item, el.jevNote);
    el.error = h("p", { class: "set-error", role: "alert", hidden: true });
    el.modelStatus = h("span", { class: "set-status", role: "status" });
    el.modelsBody = h("div", { class: "models-body" },
      el.presets, ...laneRows, el.reasons,
      h("div", { class: "set-consent" },
        h("label", { class: "check", for: "set-consent" }, el.consent, h("span", { text: "Send transcript text to cloud models" })),
        h("p", { class: "set-hint", text: "Audio never leaves this PC. With a cloud model on a lane, the recent transcript text is sent to that provider." })),
      el.jevRow,
      el.error,
      h("div", { class: "set-actions" }, el.modelStatus));
    el.modelsMissing = h("p", { class: "set-hint", hidden: true, text: "Model settings need a newer Sophist backend (GET /api/brain/settings is missing). Edit config.yaml for now." });

    // Keys: rows come from GET /api/keys each time the section opens.
    el.keysList = h("div", { class: "set-keys" });
    el.keysMissing = h("p", { class: "set-hint", hidden: true, text: "This Sophist backend can't manage keys yet (GET /api/keys is missing). Use setx in PowerShell for now." });

    // Lookups: filled from GET /api/collab/lookups when the section opens.
    el.src = {};
    const sourceItems = [
      ["notes", "Your notes", "Markdown files in a folder on this PC. Searched locally; nothing leaves the PC."],
      ["wikipedia", "Wikipedia", "Looks up names and terms on Wikipedia."],
      ["web", "Web", "Brave Search with a key (Settings → Keys), else a DuckDuckGo scrape that often gets blocked."],
    ].map(([id, label, hint]) => {
      const t = toggle(`set-src-${id}`, label, hint, () => saveSources());
      el.src[id] = t.input;
      return t.item;
    });
    el.notesPath = h("input", { id: "set-notes-path", type: "text", autocomplete: "off", spellcheck: "false", placeholder: "C:\\Users\\you\\Documents\\Notes" });
    el.notesPath.addEventListener("change", () => putLookups({ notes_path: el.notesPath.value.trim() || null }, el.notesStatus));
    el.notesPath.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); el.notesPath.blur(); } });
    el.notesStatus = h("span", { class: "set-status", role: "status" });
    el.notesInfo = h("p", { class: "set-hint" });
    el.budget = h("input", { id: "set-budget", type: "number", min: "1", max: "60", step: "1", inputmode: "numeric", class: "set-number" });
    el.budgetStatus = h("span", { class: "set-status", role: "status" });
    el.budget.addEventListener("change", () => {
      const n = Number(el.budget.value);
      putLookups({ lookup_budget_per_minute: Number.isInteger(n) ? n : 0 }, el.budgetStatus);
    });
    el.glossary = h("textarea", { id: "set-glossary", rows: "5", spellcheck: "false", placeholder: "Atlas\nJev\nPriya Raman" });
    el.glossaryStatus = h("span", { class: "set-status", role: "status" });
    el.glossary.addEventListener("change", () => putLookups({ glossary: parseTerms(el.glossary.value) }, el.glossaryStatus));
    el.lookupsError = h("p", { class: "set-error", role: "alert", hidden: true });
    el.lookupsMissing = h("p", { class: "set-hint", hidden: true, text: "This Sophist backend can't change lookups yet (GET /api/collab/lookups is missing). Edit config.yaml for now." });
    el.lookupsBody = h("div", { class: "set-panel-body" },
      h("div", { class: "set-items" }, ...sourceItems),
      h("div", { class: "set-field-block" },
        h("label", { class: "set-label", for: "set-notes-path" }, "Notes folder"),
        el.notesPath,
        h("div", { class: "set-row" }, el.notesInfo, el.notesStatus)),
      field("Look-ups per minute", el.budget, { forId: "set-budget", hint: "Automatic look-ups, at normal chattiness. The ones you tap don't count.", status: el.budgetStatus }),
      field("Names and terms", el.glossary, { forId: "set-glossary", hint: "One per line. Names speech-to-text mishears; the recap and plays use these spellings.", status: el.glossaryStatus }),
      el.lookupsError);

    // Privacy: filled from GET /api/privacy when the section opens.
    const rec = toggle("set-rec", "Save transcripts", "Keep each call's transcript on this PC so you can look back. Audio is never saved.",
      (on) => putPrivacy({ recording_enabled: on }));
    el.rec = rec.input;
    el.retention = h("select", { id: "set-retention" });
    el.retention.addEventListener("change", () => putPrivacy({ retention_days: Number(el.retention.value) }));
    el.sessionsInfo = h("p", { class: "set-hint" });
    el.privacyStatus = h("span", { class: "set-status", role: "status" });
    el.retentionField = field("Keep transcripts for", el.retention, { forId: "set-retention", hint: RETENTION_HINT, status: el.privacyStatus });
    el.retentionHint = el.retentionField.querySelector(".set-hint");
    const openFolder = h("button", { class: "btn btn-quiet", type: "button" }, "Open folder");
    openFolder.addEventListener("click", async () => {
      try {
        await transport.send("POST", "/api/privacy/open-folder");
      } catch (err) {
        toast(`Couldn't open the folder: ${err.detail || err.message}`, { kind: "error", timeout: 8000 });
      }
    });
    el.forgetBtn = h("button", { class: "btn btn-quiet btn-danger", type: "button" }, "Delete all transcripts…");
    el.forgetConfirm = h("div", { class: "set-confirm", role: "group", "aria-label": "Confirm delete", hidden: true });
    el.forgetBtn.addEventListener("click", () => confirmForget());
    el.cloudInfo = h("p", { class: "set-hint" });
    const toModels = h("button", { class: "btn-link", type: "button", onClick: () => { show("models"); tabs.models.focus(); } }, "Change in Models");
    const copyBtn = h("button", { class: "btn btn-quiet", type: "button" }, icon("copy", 14), "Copy");
    copyBtn.addEventListener("click", () => copyHeadsUp(ctx));
    el.privacyError = h("p", { class: "set-error", role: "alert", hidden: true });
    el.privacyMissing = h("p", { class: "set-hint", hidden: true, text: "This Sophist backend can't change privacy settings yet (GET /api/privacy is missing). Edit recording: in config.yaml, and use sophist forget." });
    el.privacyBody = h("div", { class: "set-panel-body" },
      h("div", { class: "set-items" }, rec.item),
      el.retentionField,
      h("div", { class: "set-field-block" },
        h("span", { class: "set-label", text: "Saved transcripts" }),
        el.sessionsInfo,
        h("div", { class: "set-actions" }, openFolder, el.forgetBtn),
        el.forgetConfirm),
      h("div", { class: "set-field-block" },
        h("span", { class: "set-label", text: "Cloud" }),
        h("p", { class: "set-hint" }, el.cloudInfo, " ", toModels)),
      h("div", { class: "set-items" },
        actionItem("Heads-up message", "A message for the call chat: that you're transcribing, what's kept, and where text goes.", copyBtn)),
      el.privacyError);

    // Display
    const theme = segmented("theme", [["system", "System"], ["light", "Light"], ["dark", "Dark"]], "set-theme-label", (v) => {
      storageSet(THEME_KEY, v);
      applyTheme(v);
    });
    el.theme = theme.inputs;
    const wrap = toggle("set-wrap", "Prizes and highlights", "Small prizes during the call and highlights at the end.", (on) => {
      storageSet(WRAP_KEY, on);
      ctx.wrap?.refresh();
      ctx.prizes?.refresh();
    });
    // Read when the next live line starts; no refresh needed.
    const strip = toggle("set-strip", "Live words in a strip", "Type words as they're heard in a strip at the bottom, not inside someone's turn.",
      (on) => storageSet(LIVE_STRIP_KEY, on));
    const costs = toggle("set-costs", "Show costs and speed", "What each model call costs and how long it takes.", (on) => {
      storageSet(COSTS_KEY, on);
      applyCosts(on);
    });
    el.wrap = wrap.input;
    el.strip = strip.input;
    el.costs = costs.input;

    // Advanced
    const devBtn = h("button", { class: "btn btn-quiet", type: "button" }, "Open");
    devBtn.addEventListener("click", () => { dlg.close(); toggleDevConsole(); });
    const stackLink = h("a", { class: "btn btn-quiet", href: "stack.html", target: "_blank", rel: "noopener" }, "Open", icon("external", 12));
    const where = h("p", { class: "set-hint" },
      "Changes made here: ", h("code", { text: "config\\settings.yaml" }),
      " on this PC. It overrides ", h("code", { text: "config.yaml" }),
      "; delete it to go back. Keys: Windows Credential Manager. Audio and display: this browser.");

    // All settings: generated from the config schema (see loadAll).
    el.allSearch = h("input", { type: "search", id: "set-all-search", autocomplete: "off", spellcheck: "false",
      placeholder: "Filter settings", "aria-label": "Filter settings" });
    el.allSearch.addEventListener("input", () => filterAll());
    el.restartBanner = h("p", { class: "set-restart", role: "status", hidden: true });
    el.allList = h("div", { class: "set-groups" });
    el.allEmpty = h("p", { class: "set-hint", hidden: true, text: "No setting matches." });
    el.allMissing = h("p", { class: "set-hint", hidden: true, text: "This Sophist backend can't list its settings yet (GET /api/settings/schema is missing)." });
    el.allBody = h("div", { class: "set-panel-body" },
      h("div", { class: "set-field-block" },
        h("span", { class: "set-label", text: "All settings" }),
        h("p", { class: "set-hint", text: "More of config.yaml. Changes save to settings.yaml; Reset goes back to config.yaml." }),
        el.allSearch),
      el.restartBanner, el.allList, el.allEmpty);

    // Frame
    const close = h("button", { class: "icon-btn", type: "button", "aria-label": "Close settings" }, icon("x", 16));
    close.addEventListener("click", () => dlg.close());

    const nav = h("nav", { class: "settings-nav", role: "tablist", "aria-label": "Settings sections", "aria-orientation": "vertical" });
    for (const s of SECTIONS) {
      const t = h("button", { class: "settings-tab", type: "button", role: "tab", id: `set-tab-${s.id}`, "aria-controls": `set-panel-${s.id}`, "aria-selected": "false", tabindex: "-1", text: s.label });
      t.addEventListener("click", () => show(s.id));
      tabs[s.id] = t;
      nav.append(t);
    }
    nav.addEventListener("keydown", (e) => {
      const next = sectionForKey(current, e.key);
      if (!next) return;
      e.preventDefault();
      show(next);
      tabs[next].focus();
    });

    const body = h("div", { class: "settings-panels" },
      panel("conversation", "What Sophist keeps in mind. Saved on this PC and kept after a restart.",
        field("Goal", el.goal, { forId: "set-goal", optional: true, hint: "One line. Plays lean toward it.", status: el.goalStatus }),
        field("Chattiness", chat.group, { labelId: "set-chat-label", hint: "How often plays show up.", status: el.chatStatus }),
        el.tagsField,
        h("p", { class: "set-hint", text: "Mode and tone are per conversation: tap the words at the top of the recap to pin one." })),
      panel("audio", "What Sophist listens to. Kept in this browser.",
        field("What you hear", el.loop, { forId: "set-loop" }),
        field("Your microphone", el.mic, { forId: "set-mic" }),
        el.audioHint),
      panel("models", "Which models write the recap, plays and look-ups. Saved on this PC and kept after a restart.",
        el.modelsBody, el.modelsMissing),
      panel("lookups", "Where Sophist looks things up, and the names it should spell right. Saved on this PC and kept after a restart.",
        el.lookupsBody, el.lookupsMissing),
      panel("keys", "Keys for cloud services. Stored in Windows Credential Manager for your Windows account, never in config files or logs. Each key is checked with its service before it's saved.",
        el.keysList, el.keysMissing),
      panel("privacy", "What's kept on this PC and what leaves it. Saved on this PC and kept after a restart.",
        el.privacyBody, el.privacyMissing),
      panel("display", "How the conversation looks. Kept in this browser.",
        field("Theme", theme.group, { labelId: "set-theme-label" }),
        h("div", { class: "set-items" }, wrap.item, strip.item, costs.item)),
      panel("advanced", null,
        h("div", { class: "set-items" },
          actionItem("Dev console", "Pipeline, speakers, model calls, gate decisions, logs and the running config. Ctrl+` toggles it.", devBtn),
          actionItem("What's in the box", "The speech, diarization and model stack Sophist runs on.", stackLink),
          actionItem("Where settings are kept", where, null)),
        el.allBody, el.allMissing));

    dlg.replaceChildren(
      h("div", { class: "pop-head settings-head" }, h("h2", { class: "pop-title", id: "settings-title", text: "Settings" }), close),
      h("div", { class: "settings-body" }, nav, body));
    built = true;
  }

  function show(id) {
    current = normalizeSection(id);
    storageSet(SECTION_KEY, current);
    for (const s of SECTIONS) {
      const on = s.id === current;
      tabs[s.id].setAttribute("aria-selected", String(on));
      tabs[s.id].tabIndex = on ? 0 : -1;
      panels[s.id].hidden = !on;
    }
    panels[current].parentElement.scrollTop = 0;
    if (current === "keys") loadKeys();
    if (current === "lookups") loadLookups();
    if (current === "privacy") loadPrivacy();
    if (current === "advanced") loadAll();
  }

  // ── Keys ──────────────────────────────────────────────────────────────────
  // The server never sends a key back: each row shows where the key comes
  // from and its last four characters.

  async function loadKeys() {
    const r = await transport.get("/api/keys");
    el.keysMissing.hidden = !!r;
    if (!r) {
      el.keysList.replaceChildren();
      return;
    }
    el.keysList.replaceChildren(...r.keys.map((k) => keyRow(k)));
  }

  function keyState(k) {
    if (k.source === "saved") return `Saved on this PC · ${k.hint}`;
    if (k.source === "config") return `From config.yaml · ${k.hint}`;
    if (k.source === "env") return `From ${k.name} · ${k.hint}`;
    return "Not set";
  }

  function keyRow(k, note) {
    const id = `key-${k.name}`;
    const input = h("input", { type: "password", id, autocomplete: "off", spellcheck: "false",
      placeholder: k.source ? "Paste a new key to replace it" : "Paste your key" });
    const save = h("button", { class: "btn btn-primary", type: "button", disabled: true }, "Save");
    const status = h("p", { class: "key-note", role: "status" });
    const controls = h("div", { class: "key-controls" }, input, save);
    const row = h("div", { class: "set-key" },
      h("div", { class: "set-key-head" },
        h("label", { class: "set-item-label", for: id, text: k.label }),
        h("span", { class: `key-state key-${k.source || "none"}`, text: keyState(k) })),
      h("p", { class: "set-hint" }, k.used_for, k.restart ? " Read when Sophist starts." : "", " ",
        h("a", { href: k.url, target: "_blank", rel: "noopener noreferrer" }, "Get a key", icon("external", 12))),
      controls,
      status);
    const setNote = (text, kind = "") => {
      status.textContent = text;
      status.className = `key-note${kind ? ` key-note-${kind}` : ""}`;
    };
    if (note) setNote(note.text, note.kind);

    input.addEventListener("input", () => {
      save.disabled = !input.value.trim();
      if (status.classList.contains("key-note-error")) setNote("");
    });
    input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !save.disabled) { e.preventDefault(); save.click(); } });
    save.addEventListener("click", async () => {
      save.disabled = true;
      input.disabled = true;
      setNote(`Checking with ${k.label}…`);
      try {
        const next = await transport.send("PUT", `/api/keys/${encodeURIComponent(k.name)}`, { value: input.value });
        const later = k.restart ? " It's used the next time Sophist starts." : "";
        const text = next.verified === true ? `Saved. ${k.label} accepted it.${later}`
          : `Saved. Couldn't reach ${k.label} to check it.${later || " It's tried on the next call."}`;
        replaceRow(row, next, { text, kind: "ok" });
      } catch (err) {
        input.disabled = false;
        save.disabled = !input.value.trim();
        setNote(err.detail || err.message, "error");
        input.focus();
      }
    });
    if (k.source === "saved") {
      const remove = h("button", { class: "btn btn-quiet", type: "button" }, "Remove");
      remove.addEventListener("click", async () => {
        remove.disabled = true;
        try {
          const next = await transport.send("DELETE", `/api/keys/${encodeURIComponent(k.name)}`);
          const fallback = next.source === "config" ? "diarization.hf_token in config.yaml"
            : next.source === "env" ? `${k.name} from the environment` : null;
          const later = k.restart ? " from the next start" : " now";
          const text = fallback ? `Removed. Using ${fallback}${later}.` : "Removed.";
          replaceRow(row, next, { text });
        } catch (err) {
          remove.disabled = false;
          setNote(err.detail || err.message, "error");
        }
      });
      controls.append(remove);
    }
    return row;
  }

  function replaceRow(row, k, note) {
    const next = keyRow(k, note);
    row.replaceWith(next);
    next.querySelector("input").focus({ preventScroll: true });
  }

  // ── Lookups ───────────────────────────────────────────────────────────────

  let lookupsPoll = null;

  async function loadLookups() {
    const r = await transport.get("/api/collab/lookups");
    el.lookupsMissing.hidden = !!r;
    el.lookupsBody.hidden = !r;
    if (r) fillLookups(r);
  }

  function fillLookups(r) {
    for (const s of r.sources) {
      const input = el.src[s.id];
      if (!input) continue;
      input.checked = s.enabled;
      input.disabled = !s.available && !s.enabled;
      input.title = s.reason || "";
    }
    if (document.activeElement !== el.notesPath) el.notesPath.value = r.notes.path || "";
    el.notesInfo.textContent = notesLine(r.notes);
    if (document.activeElement !== el.budget) el.budget.value = String(r.lookup_budget_per_minute);
    if (document.activeElement !== el.glossary) el.glossary.value = r.glossary.join("\n");
    // Indexing takes a few seconds; check back while the section is open.
    clearTimeout(lookupsPoll);
    if (r.notes.state === "indexing") {
      lookupsPoll = setTimeout(() => { if (dlg.open && current === "lookups") loadLookups(); }, 2000);
    }
  }

  function notesLine(n) {
    if (!n.path) return "Pick a folder of .md files to search your own notes.";
    switch (n.state) {
      case "waiting": return "Indexes on the first look-up.";
      case "indexing": return "Indexing…";
      case "ready": return `Indexed ${n.passages} ${n.passages === 1 ? "passage" : "passages"} from ${n.files} ${n.files === 1 ? "file" : "files"}.`;
      case "empty": return "No markdown (.md) text in this folder.";
      case "failed": return n.error || "Indexing failed; see the log.";
      default: return "Your notes are off.";
    }
  }

  // Names and terms: one per line; commas also split, for pasted lists.
  function parseTerms(text) {
    return text.split(/[\n,]/).map((t) => t.trim()).filter(Boolean);
  }

  function saveSources() {
    const sources = Object.entries(el.src).filter(([, input]) => input.checked).map(([id]) => id);
    putLookups({ sources }, null);
  }

  async function putLookups(body, statusEl) {
    el.lookupsError.hidden = true;
    try {
      const r = await transport.send("PUT", "/api/collab/lookups", body);
      if (r) fillLookups(r);
      if (statusEl) flash(statusEl, "Saved");
    } catch (err) {
      el.lookupsError.textContent = err.status === 404 ? "This Sophist backend can't change lookups yet." : err.detail || err.message;
      el.lookupsError.hidden = false;
      const r = await transport.get("/api/collab/lookups");
      if (r) fillLookups(r);
    }
  }

  // ── Privacy ───────────────────────────────────────────────────────────────

  const RETENTION_HINT = "Older ones are deleted when Sophist starts and when a call starts.";
  const RETENTION = [[1, "1 day"], [7, "7 days"], [30, "30 days"], [90, "90 days"], [365, "1 year"], [0, "Until I delete them"]];

  async function loadPrivacy() {
    const r = await transport.get("/api/privacy");
    el.privacyMissing.hidden = !!r;
    el.privacyBody.hidden = !r;
    fillCloud();
    if (r) fillPrivacy(r);
  }

  function fillPrivacy(r) {
    el.privacy = r;
    el.rec.checked = r.recording_enabled;
    const opts = RETENTION.some(([d]) => d === r.retention_days) ? RETENTION : [...RETENTION, [r.retention_days, `${r.retention_days} days`]];
    el.retention.replaceChildren(...opts.map(([d, label]) => h("option", { value: String(d) }, label)));
    el.retention.value = String(r.retention_days);
    // Saving off with nothing saved: the choice does nothing, so grey it out.
    // Saved transcripts are still pruned by it, so it stays live while any exist.
    el.retention.disabled = !r.recording_enabled && r.sessions.count === 0;
    el.retentionField.classList.toggle("is-off", el.retention.disabled);
    el.retentionHint.textContent = r.recording_enabled ? RETENTION_HINT
      : r.sessions.count ? "Saving is off. Saved ones are still deleted once they're older than this."
      : "Saving is off, so nothing is kept.";
    const s = r.sessions;
    el.sessionsInfo.replaceChildren(
      s.count
        ? `${s.count} ${s.count === 1 ? "session" : "sessions"} · ${fmtBytes(s.bytes)} · since ${fmtDay(s.oldest)}. `
        : "None saved. ",
      "In ", h("code", { text: r.dir }), ".",
      r.recording_enabled ? "" : " Saving is off; nothing new is written.");
    el.forgetBtn.disabled = s.count === 0 || (s.count === 1 && r.recording_now);
    el.forgetConfirm.hidden = true;
  }

  function fillCloud() {
    const cloud = cloudProviders(store.settings);
    el.cloudInfo.textContent = cloud.length
      ? `Transcript text (never audio) goes to ${cloud.map((c) => `${c.label} (${laneWords(c.lanes)})`).join(", ")}.`
      : "All models are local. Nothing leaves this PC.";
  }

  function confirmForget() {
    const r = el.privacy;
    if (!r) return;
    const n = r.sessions.count - (r.recording_now ? 1 : 0);
    const yes = h("button", { class: "btn btn-danger-solid", type: "button" }, `Delete ${n} ${n === 1 ? "session" : "sessions"}`);
    const no = h("button", { class: "btn btn-quiet", type: "button" }, "Cancel");
    no.addEventListener("click", () => { el.forgetConfirm.hidden = true; el.forgetBtn.focus(); });
    yes.addEventListener("click", async () => {
      yes.disabled = true;
      no.disabled = true;
      try {
        const out = await transport.send("POST", "/api/privacy/forget");
        fillPrivacy(out);
        const kept = out.kept_current ? " The call you're on keeps going." : "";
        const failed = out.failed ? ` ${out.failed} couldn't be deleted; a file is probably open.` : "";
        flash(el.privacyStatus, `Deleted ${out.deleted}.${kept}${failed}`, 6000);
        el.forgetBtn.focus();
      } catch (err) {
        el.privacyError.textContent = err.detail || err.message;
        el.privacyError.hidden = false;
        el.forgetConfirm.hidden = true;
      }
    });
    el.forgetConfirm.replaceChildren(
      h("p", { class: "set-hint", text: `Permanently delete ${n} saved ${n === 1 ? "transcript" : "transcripts"}${r.recording_now ? " (not the call you're on)" : ""}? This can't be undone.` }),
      h("div", { class: "set-actions" }, yes, no));
    el.forgetConfirm.hidden = false;
    no.focus();
  }

  async function putPrivacy(body) {
    el.privacyError.hidden = true;
    try {
      const r = await transport.send("PUT", "/api/privacy", body);
      if (r) fillPrivacy(r);
      flash(el.privacyStatus, "Saved");
    } catch (err) {
      el.privacyError.textContent = err.status === 404 ? "This Sophist backend can't change privacy settings yet." : err.detail || err.message;
      el.privacyError.hidden = false;
      loadPrivacy();
    }
  }

  // ── All settings (Advanced) ───────────────────────────────────────────────
  // Rendered from GET /api/settings/schema: the server says each field's
  // type, range, choices and whether it applies now or at the next start,
  // so nothing here is specific to one setting.

  let schema = null;

  async function loadAll() {
    const r = await transport.get("/api/settings/schema");
    el.allMissing.hidden = !!r;
    el.allBody.hidden = !r;
    if (r) renderAll(r);
  }

  function renderAll(r, focusPath) {
    schema = r;
    const byPath = new Map(r.groups.flatMap((g) => g.fields.map((f) => [f.path, f])));
    const pendingLabels = r.restart_pending.map((p) => byPath.get(p)?.label || p);
    el.restartBanner.hidden = pendingLabels.length === 0;
    el.restartBanner.textContent = `Restart Sophist to apply: ${pendingLabels.join(", ")}.`;
    el.allList.replaceChildren(...r.groups.map((g) =>
      h("section", { class: "set-group", "aria-label": g.label },
        h("h4", { class: "set-group-title", text: g.label }),
        h("div", { class: "set-items" }, ...g.fields.map(schemaRow)))));
    filterAll();
    if (focusPath) document.getElementById(fieldId(focusPath))?.focus({ preventScroll: true });
  }

  const fieldId = (path) => `set-f-${path.replaceAll(".", "-")}`;

  function fmtValue(f, v) {
    if (v === null || v === undefined) return "none";
    if (f.type === "bool") return v ? "on" : "off";
    return String(v);
  }

  function schemaRow(f) {
    const id = fieldId(f.path);
    let control;
    if (f.type === "bool") {
      control = h("input", { type: "checkbox", role: "switch", class: "switch", id });
      control.checked = !!f.value;
    } else if (f.type === "choice") {
      control = h("select", { id, class: "set-compact" }, ...f.choices.map((c) => h("option", { value: c }, String(c))));
      control.value = f.value;
    } else if (f.type === "int" || f.type === "float") {
      control = h("input", { type: "number", id, class: "set-compact", inputmode: f.type === "int" ? "numeric" : "decimal",
        step: f.type === "int" ? "1" : "any", min: f.min ?? null, max: f.max ?? null,
        placeholder: f.nullable ? "none" : null });
      control.value = f.value ?? "";
    } else {
      control = h("input", { type: "text", id, class: "set-compact", autocomplete: "off", spellcheck: "false" });
      control.value = f.value ?? "";
    }
    const status = h("span", { class: "set-status", role: "status" });
    const note = h("p", { class: "key-note key-note-error", role: "alert" });
    const meta = [`Default ${fmtValue(f, f.default)}`];
    if (f.min != null && f.max != null) meta.push(`${f.min}–${f.max}`);
    if (!f.live) meta.push("applies at the next start");
    const badges = [];
    if (f.restart_pending) badges.push(h("span", { class: "set-badge set-badge-restart", text: "Restart needed" }));
    if (f.saved) {
      badges.push(h("button", { class: "btn-link set-reset", type: "button", "aria-label": `Reset ${f.label} to config.yaml`,
        onClick: () => patchAll({ reset: [f.path] }, f.path, status, note) }, "Reset"));
    }
    control.addEventListener("change", () => {
      let v;
      if (f.type === "bool") v = control.checked;
      else if (f.type === "int" || f.type === "float") v = control.value.trim() === "" ? (f.nullable ? null : control.value) : Number(control.value);
      else v = control.value;
      patchAll({ set: { [f.path]: v } }, f.path, status, note);
    });
    if (control.tagName === "INPUT" && control.type !== "checkbox") {
      control.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); control.blur(); } });
    }
    return h("div", { class: "set-item set-item-schema", dataset: { search: `${f.label} ${f.help} ${f.path}`.toLowerCase() } },
      h("div", { class: "set-item-text" },
        h("div", { class: "set-item-head" }, h("label", { class: "set-item-label", for: id, text: f.label }), ...badges),
        h("p", { class: "set-hint", text: f.help }),
        h("p", { class: "set-meta", text: meta.join(" · ") }),
        note),
      h("div", { class: "set-item-control" }, control, status));
  }

  async function patchAll(body, path, status, note) {
    note.textContent = "";
    try {
      const r = await transport.send("PATCH", "/api/settings", body);
      renderAll(r, path);
      const row = document.getElementById(fieldId(path))?.closest(".set-item");
      const s = row?.querySelector(".set-status");
      if (s) flash(s, "Saved");
    } catch (err) {
      note.textContent = err.status === 404 ? "This Sophist backend can't change these settings yet." : err.detail || err.message;
      if (schema) {
        // Put the control back to what's saved; keep the reason on screen.
        const text = note.textContent;
        renderAll(schema, path);
        const row = document.getElementById(fieldId(path))?.closest(".set-item");
        const n = row?.querySelector(".key-note");
        if (n) n.textContent = text;
      }
    }
  }

  function filterAll() {
    const q = el.allSearch.value.trim().toLowerCase();
    for (const group of el.allList.children) {
      let shown = 0;
      for (const row of group.querySelectorAll(".set-item-schema")) {
        const hit = !q || row.dataset.search.includes(q);
        row.hidden = !hit;
        if (hit) shown++;
      }
      group.hidden = shown === 0;
    }
    el.allEmpty.hidden = !q || [...el.allList.children].some((g) => !g.hidden);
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
    el.reasons.replaceChildren(...unavailable.map((p) => h("li", {}, h("strong", { text: `${p.label}: ` }), p.reason,
      p.cloud ? [" ", h("button", { class: "btn-link", type: "button", onClick: () => { show("keys"); tabs.keys.focus(); } }, "Add a key")] : null)));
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
    fillLineTags();
    fillAudio();
    fillModelsSection();
  }

  function fillLineTags() {
    const s = ctx.lineTags?.state();
    el.tagsField.hidden = !s?.enabled;
    if (!s?.enabled) return;
    if (el.tags[s.level]) el.tags[s.level].checked = true;
    el.tagsHint.textContent = LEVEL_HINT[s.level];
  }

  // ── Saves ─────────────────────────────────────────────────────────────────

  function flash(statusEl, text, ms = 2500) {
    statusEl.textContent = text;
    setTimeout(() => { if (statusEl.textContent === text) statusEl.textContent = ""; }, ms);
  }

  function fmtBytes(n) {
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
    return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  }

  function fmtDay(iso) {
    const d = new Date(iso);
    return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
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

  async function saveLineTags(v) {
    if (!ctx.lineTags || v === ctx.lineTags.state().level) return;
    try {
      await ctx.lineTags.setLevel(v);
      flash(el.tagsStatus, "Saved");
    } catch (err) {
      fillLineTags();
      toast(`Couldn't save: ${err.detail || err.message}`, { kind: "error", timeout: 8000 });
    }
  }

  function saveChattiness(v) {
    if (v === store.goal?.chattiness) return;
    putGoal({ chattiness: v }, el.chatStatus);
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

  // `section` opens straight to one part ("models" from the cloud chip).
  function open(section) {
    if (!built) build();
    if (isPopoverOpen()) closePopover({ returnFocus: false });
    dirty = false;
    el.error.hidden = true;
    fillAll();
    if (store.devices === null) ctx.capture.loadDevices();
    show(section || current);
    if (!dlg.open) dlg.showModal();
    gear.setAttribute("aria-expanded", "true");
    if (section === "models") el.lanes.fast.provider.focus({ preventScroll: true });
    else tabs[current].focus();
  }

  gear.addEventListener("click", () => {
    if (dlg.open) dlg.close();
    else open();
  });
  dlg.addEventListener("close", () => gear.setAttribute("aria-expanded", "false"));
  // A click on the backdrop (outside the dialog box) closes it.
  dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });

  store.on("goal", () => { if (built) fillGoal(); });
  store.on("line_tags_state", () => { if (built) fillLineTags(); });
  store.on("devices", () => { if (built) fillAudio(); });
  store.on("capture", () => { if (built) fillAudio(); });
  store.on("settings", () => { if (built) { fillModelsSection(); fillCloud(); } });
  store.on("reset", () => { if (built && dlg.open) fillAll(); });

  return { open };
}
