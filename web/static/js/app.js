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
  $("summary-pill-stat").textContent = now || "summary updated";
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
  $("summary-pill").addEventListener("click", toggleSummaryExpanded);
  $("capture-error-dismiss").addEventListener("click", () => {
    $("capture-error").hidden = true;
  });
  watchScroll();
}

init();
