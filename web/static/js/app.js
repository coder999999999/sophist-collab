// Sophist Collab — Phase 1 web UI.
//
// Single conversation column. Three regions: header (goal + audio + start),
// summary pill (top of conversation), conversation spine (transcript rows).
// Auto-scrolls to bottom unless the user scrolled up. Goal editor modal
// flips visibility on click; verbosity radio is part of the same modal.
//
// No persona, no steelman, no chip rendering, no fallacy handlers — the
// quiet-co-pilot brain doesn't generate any of those.

const $ = (id) => document.getElementById(id);

const state = {
  capture: { state: "stopped", source: "wasapi" },
  goal: { text: "", sources: [], verbosity: "low", argue_mode: "off" },
  utteranceCount: 0,
  firstUtteranceTs: null,
  autoScroll: true,
  lastRow: null,
};

async function init() {
  await Promise.allSettled([loadGoal(), loadDevices()]);
  wireUI();
  connectWs();
  if (window.location.hash.includes("console=open")) {
    const pill = $("devconsole-pill");
    if (pill) pill.hidden = false;
  }
}

// ── REST helpers ──────────────────────────────────────────────────────────

async function apiGet(path) {
  const r = await fetch(`/api${path}`);
  if (!r.ok) throw new Error(`GET ${path} → ${r.status}`);
  return await r.json();
}

async function apiSend(method, path, body) {
  const r = await fetch(`/api${path}`, {
    method,
    headers: { "content-type": "application/json" },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!r.ok) {
    const txt = await r.text().catch(() => "");
    throw new Error(`${method} ${path} → ${r.status}: ${txt}`);
  }
  return r.status === 204 ? null : await r.json();
}

// ── Goal ──────────────────────────────────────────────────────────────────

async function loadGoal() {
  try {
    const g = await apiGet("/collab/goal");
    state.goal = g;
    renderGoal();
  } catch (e) {
    console.warn("loadGoal", e);
  }
}

function renderGoal() {
  const txt = (state.goal.text || "").trim();
  $("goal-text").textContent = txt || "(no goal set)";
  $("goal-edit").value = txt;
  const v = state.goal.verbosity || "low";
  document.querySelectorAll('input[name="verbosity"]').forEach((el) => {
    el.checked = el.value === v;
  });
  const argueSel = $("argue-mode");
  if (argueSel) argueSel.value = state.goal.argue_mode || "off";
}

async function saveArgueMode(mode) {
  try {
    const updated = await apiSend("PUT", "/collab/goal", { argue_mode: mode });
    state.goal = updated;
    renderGoal();
  } catch (e) {
    showError(`Could not set argue mode: ${e.message}`);
  }
}

async function saveGoal() {
  const text = $("goal-edit").value;
  const verbEl = document.querySelector('input[name="verbosity"]:checked');
  const verbosity = verbEl ? verbEl.value : state.goal.verbosity;
  try {
    const updated = await apiSend("PUT", "/collab/goal", { text, verbosity });
    state.goal = updated;
    renderGoal();
    closeGoalModal();
  } catch (e) {
    showError(`Could not save goal: ${e.message}`);
  }
}

function openGoalModal() {
  renderGoal();
  $("goal-modal").hidden = false;
  $("goal-edit").focus();
}

function closeGoalModal() {
  $("goal-modal").hidden = true;
}

// ── Audio devices ─────────────────────────────────────────────────────────

async function loadDevices() {
  try {
    const { devices } = await apiGet("/devices");
    const sel = $("audio-source");
    sel.innerHTML = "";
    const loopback = (devices || []).filter((d) => d.is_loopback);
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "Default loopback";
    sel.appendChild(placeholder);
    for (const d of loopback) {
      const opt = document.createElement("option");
      opt.value = String(d.index);
      opt.textContent = d.name + (d.is_default ? " · default" : "");
      sel.appendChild(opt);
    }
  } catch (e) {
    console.warn("loadDevices", e);
  }
}

// ── Capture control ───────────────────────────────────────────────────────

async function toggleCapture() {
  if (state.capture.state === "listening") {
    try {
      await apiSend("POST", "/capture/stop", {});
    } catch (e) {
      showError(`Stop failed: ${e.message}`);
    }
    return;
  }
  const sel = $("audio-source");
  const idx = sel.value ? parseInt(sel.value, 10) : null;
  try {
    await apiSend("POST", "/capture/start", {
      loopback_device_index: idx,
      mic_device_index: null,
    });
  } catch (e) {
    showError(`Start failed: ${e.message}`);
  }
}

function renderCaptureState() {
  const live = state.capture.state === "listening";
  $("start-label").textContent = live ? "Stop" : "Start";
  $("start-stop").classList.toggle("live", live);
}

// ── Conversation spine ────────────────────────────────────────────────────

const SPEAKER_COLORS = [
  "#5fa8d3", "#e8a87c", "#85d4a1", "#d8929c",
  "#b39ddb", "#f4d35e", "#a3c4bc", "#ff8b94",
];
const speakerColorMap = new Map();

function colorForSpeaker(label) {
  if (!speakerColorMap.has(label)) {
    const i = speakerColorMap.size % SPEAKER_COLORS.length;
    speakerColorMap.set(label, SPEAKER_COLORS[i]);
  }
  return speakerColorMap.get(label);
}

function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "";
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function renderUtterance(p) {
  const spine = $("spine");
  const empty = spine.querySelector(".empty-state");
  if (empty) empty.remove();

  const row = document.createElement("article");
  row.className = "utterance";
  row.dataset.utteranceId = p.id || "";

  const speaker = document.createElement("span");
  speaker.className = "u-speaker";
  speaker.textContent = p.display_name || p.speaker_label || "?";
  speaker.style.color = colorForSpeaker(p.speaker_label || p.display_name || "?");

  const text = document.createElement("span");
  text.className = "u-text";
  text.textContent = p.text || "";

  const ts = document.createElement("span");
  ts.className = "u-time";
  ts.textContent = fmtTime(p.timestamp);

  row.append(speaker, text, ts);
  spine.appendChild(row);
  state.lastRow = row;

  state.utteranceCount += 1;
  if (state.firstUtteranceTs === null && p.timestamp) {
    state.firstUtteranceTs = new Date(p.timestamp).getTime();
  }
  updateSummaryPillStat();

  if (state.autoScroll) {
    requestAnimationFrame(() => {
      row.scrollIntoView({ block: "end", behavior: "smooth" });
    });
  }
}

function watchScroll() {
  const main = document.querySelector(".conversation");
  if (!main) return;
  main.addEventListener("scroll", () => {
    const fromBottom = main.scrollHeight - main.scrollTop - main.clientHeight;
    state.autoScroll = fromBottom < 80;
  });
}

// ── Summary pill ──────────────────────────────────────────────────────────

function updateSummaryPillStat() {
  const stat = $("summary-pill-stat");
  if (!state.utteranceCount) {
    stat.textContent = "no summary yet";
    return;
  }
  const minutes = state.firstUtteranceTs
    ? Math.max(1, Math.round((Date.now() - state.firstUtteranceTs) / 60000))
    : 0;
  stat.textContent = minutes
    ? `${state.utteranceCount} utterances · ~${minutes} min`
    : `${state.utteranceCount} utterances`;
}

function renderSummary(payload) {
  const now = (payload.now || "").trim();
  const bullets = payload.recent_bullets || [];
  $("summary-now").textContent = now;
  const list = $("summary-bullets");
  list.innerHTML = "";
  for (const b of bullets) {
    const li = document.createElement("li");
    li.textContent = b;
    list.appendChild(li);
  }
  $("summary-pill-time").textContent = fmtTime(payload.ts);
  // Pill always shows the running stats, never the "now" text — otherwise
  // the sentence duplicates once the expanded panel is open. The "now"
  // and the bullets live exclusively in the expanded section.
  updateSummaryPillStat();
}

function toggleSummaryExpanded() {
  const expanded = $("summary-expanded");
  const pill = $("summary-pill");
  const isOpen = !expanded.hidden;
  expanded.hidden = isOpen;
  pill.setAttribute("aria-expanded", String(!isOpen));
}

// ── Errors ────────────────────────────────────────────────────────────────

let _errorTimer = null;
function showError(msg) {
  const banner = $("capture-error");
  $("capture-error-msg").textContent = msg;
  banner.hidden = false;
  if (_errorTimer) clearTimeout(_errorTimer);
  _errorTimer = setTimeout(() => { banner.hidden = true; }, 8000);
}

// ── Event bus (WebSocket) ─────────────────────────────────────────────────

function connectWs() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws/events`);
  ws.addEventListener("message", (msg) => {
    try {
      const ev = JSON.parse(msg.data);
      handleEvent(ev);
    } catch (e) {
      console.warn("ws.parse", e);
    }
  });
  ws.addEventListener("close", () => {
    setTimeout(connectWs, 1500);
  });
  ws.addEventListener("error", () => {
    try { ws.close(); } catch {}
  });
}

function handleEvent(ev) {
  switch (ev.topic) {
    case "transcript.utterance":
      renderUtterance(ev.data || {});
      break;
    case "collab.summary":
      renderSummary(ev.data || {});
      break;
    case "collab.lookup":
      renderLookup(ev.data || {});
      break;
    case "collab.suggestion":
      renderSuggestion(ev.data || {});
      break;
    case "collab.goal_changed":
      state.goal = ev.data || state.goal;
      renderGoal();
      break;
    case "capture.state":
      state.capture = { ...state.capture, ...(ev.data || {}) };
      renderCaptureState();
      break;
    case "error":
      if (ev.data && ev.data.message) showError(ev.data.message);
      break;
    default:
      break;
  }
}

// ── Inline lookup card ────────────────────────────────────────────────────

const SOURCE_LABEL = { notes: "Notes", web: "Web", wikipedia: "Wikipedia" };

function renderLookup(payload) {
  const anchorId = payload.anchor_utterance_id || "";
  const anchor = anchorId
    ? document.querySelector(`.utterance[data-utterance-id="${cssEscape(anchorId)}"]`)
    : null;
  // If we can't find the anchor (e.g. utterance scrolled off and was
  // re-rendered), drop the card under the most recent row.
  const after = anchor || (state.lastRow && state.lastRow.isConnected ? state.lastRow : null);
  const card = buildLookupCard(payload);
  if (after && after.parentNode) {
    after.parentNode.insertBefore(card, after.nextSibling);
  } else {
    $("spine").appendChild(card);
  }
  if (state.autoScroll) {
    requestAnimationFrame(() => card.scrollIntoView({ block: "end", behavior: "smooth" }));
  }
}

function buildLookupCard(p) {
  const card = document.createElement("article");
  card.className = "lookup-card";

  const head = document.createElement("header");
  head.className = "lookup-head";

  const tag = document.createElement("span");
  tag.className = `lookup-tag lookup-tag-${(p.source || "web").toLowerCase()}`;
  tag.textContent = SOURCE_LABEL[p.source] || p.source || "Lookup";
  head.appendChild(tag);

  const title = document.createElement("span");
  title.className = "lookup-title";
  title.textContent = p.title || p.query || "Result";
  head.appendChild(title);

  const dismiss = document.createElement("button");
  dismiss.className = "lookup-dismiss";
  dismiss.type = "button";
  dismiss.title = "Dismiss";
  dismiss.setAttribute("aria-label", "Dismiss");
  dismiss.textContent = "✕";
  dismiss.addEventListener("click", () => card.remove());
  head.appendChild(dismiss);

  const body = document.createElement("p");
  body.className = "lookup-body";
  body.textContent = p.body || "";

  const foot = document.createElement("footer");
  foot.className = "lookup-foot";
  if (p.trigger_text) {
    const trig = document.createElement("span");
    trig.className = "lookup-trigger";
    trig.textContent = `triggered by: "${p.trigger_text}"`;
    foot.appendChild(trig);
  }
  if (p.url_or_path) {
    const link = document.createElement("a");
    link.className = "lookup-link";
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.href = looksLikeUrl(p.url_or_path) ? p.url_or_path : "#";
    link.textContent = sourceLinkLabel(p);
    if (!looksLikeUrl(p.url_or_path)) {
      // Local file path — clicking shouldn't navigate; copy instead.
      link.addEventListener("click", (e) => {
        e.preventDefault();
        navigator.clipboard?.writeText(p.url_or_path).catch(() => {});
      });
    }
    foot.appendChild(link);
  }

  card.append(head, body, foot);
  return card;
}

function looksLikeUrl(s) {
  return typeof s === "string" && /^https?:\/\//i.test(s);
}

// ── Inline suggestion pill ────────────────────────────────────────────────

const SUGGESTION_KIND_LABEL = {
  ask_about: "Ask",
  mention: "Mention",
  clarify: "Clarify",
  "argue:steelman": "Steelman",
  "argue:push_back": "Push back",
  "argue:devils_advocate": "Devil's advocate",
};
const SUGGESTION_KIND_ICON = {
  ask_about: "?",
  mention: "→",
  clarify: "…",
  "argue:steelman": "▲",
  "argue:push_back": "⇦",
  "argue:devils_advocate": "⚡",
};

function renderSuggestion(payload) {
  const anchorId = payload.anchor_utterance_id || "";
  const anchor = anchorId
    ? document.querySelector(`.utterance[data-utterance-id="${cssEscape(anchorId)}"]`)
    : null;
  const after = anchor || (state.lastRow && state.lastRow.isConnected ? state.lastRow : null);
  const pill = buildSuggestionPill(payload);
  if (after && after.parentNode) {
    // Drop the pill AFTER any lookup cards already attached to this anchor,
    // so the visual order is [utterance · lookups · suggestion].
    let target = after;
    while (target.nextSibling && target.nextSibling.classList?.contains("lookup-card")) {
      target = target.nextSibling;
    }
    target.parentNode.insertBefore(pill, target.nextSibling);
  } else {
    $("spine").appendChild(pill);
  }
  if (state.autoScroll) {
    requestAnimationFrame(() => pill.scrollIntoView({ block: "end", behavior: "smooth" }));
  }
}

function buildSuggestionPill(p) {
  const kind = (p.kind || "ask_about").toLowerCase();
  // "argue:<mode>" becomes suggestion-argue--<mode> so the CSS can style
  // argue variants distinctly from soft suggestions. Colons in class
  // names are legal but a pain to select, so we split them out.
  const kindClass = kind.replace(":", "--");
  const pill = document.createElement("article");
  pill.className = `suggestion-pill suggestion-${kindClass}`;
  if (kind.startsWith("argue:")) pill.classList.add("suggestion-is-argue");

  const icon = document.createElement("span");
  icon.className = "suggestion-icon";
  icon.textContent = SUGGESTION_KIND_ICON[kind] || "·";
  pill.appendChild(icon);

  const body = document.createElement("div");
  body.className = "suggestion-body";

  const tag = document.createElement("span");
  tag.className = "suggestion-tag";
  tag.textContent = SUGGESTION_KIND_LABEL[kind] || "Note";
  body.appendChild(tag);

  const text = document.createElement("span");
  text.className = "suggestion-text";
  text.textContent = p.text || "";
  body.appendChild(text);

  if (p.quote) {
    const quote = document.createElement("span");
    quote.className = "suggestion-quote";
    quote.textContent = `"${p.quote}"`;
    body.appendChild(quote);
  }

  pill.appendChild(body);

  const dismiss = document.createElement("button");
  dismiss.className = "suggestion-dismiss";
  dismiss.type = "button";
  dismiss.title = "Dismiss";
  dismiss.setAttribute("aria-label", "Dismiss");
  dismiss.textContent = "✕";
  dismiss.addEventListener("click", () => pill.remove());
  pill.appendChild(dismiss);

  return pill;
}

function sourceLinkLabel(p) {
  if (p.source === "notes") return `📓 ${shortPath(p.url_or_path)}`;
  if (p.source === "wikipedia") return "wikipedia ↗";
  return shortDomain(p.url_or_path) + " ↗";
}

function shortPath(p) {
  if (!p) return "(notes)";
  const parts = String(p).replace(/\\/g, "/").split("/");
  return parts.slice(-2).join("/");
}

function shortDomain(u) {
  try { return new URL(u).hostname.replace(/^www\./, ""); }
  catch { return "source"; }
}

function cssEscape(s) {
  if (window.CSS && CSS.escape) return CSS.escape(s);
  return String(s).replace(/["\\\n\r\0]/g, "\\$&");
}

// ── UI wiring ─────────────────────────────────────────────────────────────

function wireUI() {
  $("goal-button").addEventListener("click", openGoalModal);
  $("goal-modal-close").addEventListener("click", closeGoalModal);
  $("goal-cancel").addEventListener("click", closeGoalModal);
  $("goal-save").addEventListener("click", saveGoal);
  $("goal-modal").addEventListener("click", (e) => {
    if (e.target === $("goal-modal")) closeGoalModal();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("goal-modal").hidden) closeGoalModal();
  });
  $("start-stop").addEventListener("click", toggleCapture);
  const argueSel = $("argue-mode");
  if (argueSel) argueSel.addEventListener("change", (e) => saveArgueMode(e.target.value));
  $("summary-pill").addEventListener("click", toggleSummaryExpanded);
  $("capture-error-dismiss").addEventListener("click", () => {
    $("capture-error").hidden = true;
  });
  watchScroll();
}

init();
