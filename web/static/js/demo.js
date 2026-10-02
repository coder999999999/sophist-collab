// Demo transport (?demo=1). Replays fixtures/demo-session.json as if it were
// the backend: same REST paths, same event topics, same payload shapes as
// docs/sidekick-contract.md. Nothing here touches the network except loading
// the fixture file.
//
// URL knobs:  ?demo=1            first-run state; press Start to play the call
//             &join=1            open mid-call (older plays, catch-me-up pill)
//             &speed=4           replay speed (default from fixture, 4x)
//             &stress=2000       seed N extra utterances before joining (perf check)
//             &discord=1         pretend Discord RPC is connected (presence, speaking names)

import { ApiError } from "./api.js";
import { snippet, toast } from "./dom.js";
import { isBackchannel } from "./logic/transcript.js";
import { LEVELS as TAG_LEVELS, allowedTags } from "./logic/linetags.js";
import { pushTopic } from "./logic/topics.js";

const MODES = ["unknown", "casual", "debate", "interview_candidate", "interview_interviewer", "meeting", "support"];
const CHATTINESS = ["quiet", "normal", "chatty"];
const TONES = ["straight", "playful", "dry", "sharp"];
const ACTIONS = ["lookup", "fact_check", "respond", "explain", "catch_up", "followup"];
const VOTES = ["up", "down", "pin", "dismiss"];
const ACTION_KIND = { lookup: "fact", fact_check: "check", respond: "scaffold", explain: "explain", catch_up: "catchup", followup: "answer" };
// Line tags for the fixture's lines (fixture id → [tag, quote]), so the
// look can be checked without a model. ?tags=fun|all starts with them on.
const DEMO_LINE_TAGS = {
  u13: ["worried", "i don't want a repeat"],
  u18: ["sarcastic", "under a second on staging"],
  u19: ["frustrated", "the worst possible time"],
  u29: ["joking", "someone pressing the button"],
};
const FOLLOWUP_SPEC ={ steps: ["Digging into “{snippet}”…", "Reading the card against the transcript…"] };

// A stand-in Discord avatar for the first member, inline so the demo stays offline.
const DEMO_AVATAR = "data:image/svg+xml," + encodeURIComponent(
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" fill="#5865f2"/>' +
  '<circle cx="32" cy="26" r="11" fill="#fff"/><ellipse cx="32" cy="56" rx="20" ry="14" fill="#fff"/></svg>');

// The demo's "you": the signed-in Discord user, whose picture goes on You turns.
const DEMO_SELF = "dme";
const DEMO_SELF_AVATAR = "data:image/svg+xml," + encodeURIComponent(
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" fill="#3ba55c"/>' +
  '<circle cx="32" cy="26" r="11" fill="#fff"/><ellipse cx="32" cy="56" rx="20" ry="14" fill="#fff"/></svg>');

const clone = (x) => (x == null ? x : JSON.parse(JSON.stringify(x)));
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

// USD per token (in, out). Demo-only, matched on model substring (first
// match wins); OpenRouter list prices from docs/cloud-costs.md.
const RATES = [
  ["sonnet", 2e-6, 10e-6], ["haiku", 1e-6, 5e-6], ["opus", 5e-6, 25e-6],
  ["gemini-3.1-flash-lite", 0.25e-6, 1.5e-6], ["flash-lite", 0.1e-6, 0.4e-6], ["gemini-3.5-flash", 1.5e-6, 9e-6],
  ["gpt-oss", 0.037e-6, 0.17e-6], ["deepseek", 0.084e-6, 0.168e-6], ["gpt-5.4-mini", 0.75e-6, 4.5e-6], ["luna", 0.2e-6, 1.2e-6],
];

export async function createDemoTransport(params) {
  const res = await fetch("./fixtures/demo-session.json");
  if (!res.ok) throw new Error(`Demo fixture missing (HTTP ${res.status}).`);
  const fx = await res.json();

  const speed = Number(params.get("speed")) || fx.meta.speed || 4;
  const stressN = Math.min(Number(params.get("stress")) || 0, 20000);
  const fakeDiscord = params.get("discord") === "1";
  const names = [...new Set(fx.timeline.filter((e) => e.topic === "transcript.utterance" && !e.data.is_user).map((e) => e.data.display_name))];
  const discordState = {
    enabled: true, connected: true, connecting: false, last_error: null, channel_name: "demo-voice", self_id: DEMO_SELF,
    members: [
      ...[...names, "Dana", "Eli", "Fox"].map((n, i) => ({ user_id: `d${i}`, username: n.toLowerCase(), display: n, avatar_url: i === 0 ? DEMO_AVATAR : null, speaking: false, mute: false, deaf: false })),
      { user_id: DEMO_SELF, username: "sam", display: "Sam", avatar_url: DEMO_SELF_AVATAR, speaking: false, mute: false, deaf: false },
    ],
  };

  let handlers = {};
  let session = 0;
  let prefix = "";
  let clockBase = Date.now();
  let scriptT = 0;
  let idx = 0;
  let running = false;
  let lastWall = performance.now();
  let counters = { tap: 0, req: 0, call: 0 };
  let detected = { mode: "unknown", mode_confidence: 0 };
  let detectedTone = { tone: "straight", tone_confidence: 0 };

  const srv = {
    utterances: [], plays: [], topic: null, topics: [], calls: [],
    goal: clone(fx.goal), settings: clone(fx.settings),
    capture: { state: "stopped", device_name: "" },
    wrap: null,
    prizes: { prizes: [], changed: [], utterance_id: null },
    lineTags: { level: TAG_LEVELS.includes(params.get("tags")) ? params.get("tags") : "off", tags: [] },
    // Settings → Lookups and Privacy. A notes folder containing "missing"
    // is rejected; any other path indexes in about two seconds.
    lookups: {
      sources: ["wikipedia"], notes_path: null, notes_state: "off", budget: 6, glossary: ["Atlas", "Priya"],
    },
    privacy: {
      recording_enabled: true, retention_days: 30, dir: String.raw`C:\Users\you\sophist-collab\sessions`,
      sessions: { count: 12, oldest: "2026-09-02T10:14:00", newest: "2026-09-29T16:40:00", bytes: 1_380_000 },
    },
    // Settings → Advanced → All settings (fixture generated from the real
    // schema: settings_schema.describe on a default Config).
    schema: clone(fx.settings_schema),
    // Settings → Keys. OpenRouter comes from the environment so the cloud
    // presets work; the rest start empty. A key starting "bad" is rejected.
    keys: [
      { name: "OPENROUTER_API_KEY", label: "OpenRouter", used_for: "Cloud models, including the Cloud presets.", url: "https://openrouter.ai/keys", source: "env", hint: "…7f2c" },
      { name: "OPENAI_API_KEY", label: "OpenAI", used_for: "OpenAI models on a lane.", url: "https://platform.openai.com/api-keys", source: null, hint: null },
      { name: "TYPESAFE_API_KEY", label: "TypeSafe", used_for: "The Jev gate in front of the fast lane.", url: "https://typesafe.ai", source: null, hint: null },
      { name: "HF_TOKEN", label: "Hugging Face", used_for: "Downloads the speaker-diarization models. Also accept the model terms on the pyannote pages (see config.example.yaml).", url: "https://huggingface.co/settings/tokens", source: "config", hint: "…9aQe", restart: true },
      { name: "BRAVE_SEARCH_API_KEY", label: "Brave Search", used_for: "Web look-ups. Without it, web search falls back to a DuckDuckGo scrape that often gets blocked.", url: "https://brave.com/search/api/", source: null, hint: null },
    ],
  };

  const iso = (t) => new Date(clockBase + t * 1000).toISOString();
  const emit = (topic, data) => handlers.onEvent?.(topic, data);
  const providerOf = (id) => srv.settings.providers.find((p) => p.id === id);

  function costFor(lane, inTok, outTok) {
    const { provider, model } = srv.settings[lane];
    if (!providerOf(provider)?.cloud) return 0;
    const rate = RATES.find(([k]) => model.includes(k)) || ["", 1e-6, 5e-6];
    return +(inTok * rate[1] + outTok * rate[2]).toFixed(5);
  }

  function materialize(ev, t) {
    const d = clone(ev.data);
    const p = (id) => (id ? `${prefix}${id}` : id);
    switch (ev.topic) {
      case "transcript.utterance":
        d.id = p(d.id);
        d.timestamp = iso(t);
        break;
      case "collab.topic":
        d.anchor_utterance_id = p(d.anchor_utterance_id);
        d.ts = iso(t);
        detected = { mode: d.mode, mode_confidence: d.mode_confidence };
        if (srv.goal.mode_override) {
          d.mode = srv.goal.mode_override;
          d.mode_confidence = 1;
          d.mode_source = "user";
        }
        // Fixture rows predate tone; default it so the chip has a word.
        if (!d.tone) Object.assign(d, { tone: "straight", tone_confidence: 0, tone_source: "auto" });
        detectedTone = { tone: d.tone, tone_confidence: d.tone_confidence };
        if (srv.goal.tone_override) {
          d.tone = srv.goal.tone_override;
          d.tone_confidence = 1;
          d.tone_source = "user";
        }
        break;
      case "collab.play": {
        d.id = p(d.id);
        d.anchor_utterance_id = p(d.anchor_utterance_id);
        d.ts = iso(t);
        Object.assign(d, srv.settings[d.lane]);
        d.cost_usd = d.lane === "deep" ? costFor("deep", 3100, 320) : costFor("fast", 1500, 150);
        break;
      }
      case "brain.call":
        d.id = p(d.id);
        d.ts = iso(t);
        Object.assign(d, srv.settings[d.lane]);
        d.cost_usd = costFor(d.lane, d.input_tokens, d.output_tokens);
        break;
      default:
        break;
    }
    return d;
  }

  function record(topic, d) {
    const cap = stressN ? Infinity : 300;
    if (topic === "transcript.utterance") {
      srv.utterances.push(d);
      if (srv.utterances.length > cap) srv.utterances.shift();
    } else if (topic === "collab.play") {
      srv.plays.push(d);
      if (srv.plays.length > (stressN ? Infinity : 50)) srv.plays.shift();
    } else if (topic === "collab.topic") {
      srv.topic = d;
      srv.topics = pushTopic(srv.topics, d).history;
    } else if (topic === "brain.call") {
      srv.calls.push(d);
      if (srv.calls.length > 5000) srv.calls.shift();
    }
  }

  // `name` null: nobody; `true`: the demo's you.
  function setSpeaking(name) {
    if (!fakeDiscord) return;
    for (const m of discordState.members) m.speaking = name === true ? m.user_id === DEMO_SELF : m.display === name;
    emit("discord.state", clone(discordState));
  }

  function fire(ev, t, silent = false) {
    const d = materialize(ev, t);
    record(ev.topic, d);
    if (ev.topic === "transcript.utterance") {
      if (!silent) emit(ev.topic, d);
      updatePrizes(d.id, silent);
      tagLines([d], silent);
      if (!silent) setSpeaking(null);
      return;
    }
    if (!silent && ev.topic === "transcript.partial" && !d.is_user) {
      const next = fx.timeline.slice(idx).find((e) => e.topic === "transcript.utterance" && !e.data.is_user);
      if (next) setSpeaking(next.data.display_name);
    }
    if (!silent && ev.topic === "transcript.partial" && d.is_user) setSpeaking(true);
    if (!silent) emit(ev.topic, d);
    if (!silent && ev.topic === "transcript.utterance" && !d.is_user) setSpeaking(null);
  }

  // The tagger's round lands a beat after the lines it read.
  function tagLines(utts, silent) {
    const allowed = allowedTags(srv.lineTags.level);
    const have = new Set(srv.lineTags.tags.map((t) => t.utterance_id));
    const tags = [];
    for (const u of utts) {
      const [tag, quote] = DEMO_LINE_TAGS[u.id.slice(prefix.length)] || [];
      if (tag && allowed.includes(tag) && !have.has(u.id)) tags.push({ utterance_id: u.id, tag, quote });
    }
    if (!tags.length) return;
    srv.lineTags.tags.push(...tags);
    if (silent) return;
    const s = session;
    setTimeout(() => { if (s === session) emit("collab.line_tags", { level: srv.lineTags.level, tags: clone(tags) }); }, 900);
  }

  function lineTagsSnapshot() {
    return { enabled: true, level: srv.lineTags.level, levels: [...TAG_LEVELS], tags: clone(srv.lineTags.tags) };
  }

  function putLineTags(body = {}) {
    if (!TAG_LEVELS.includes(body.level)) throw new ApiError(400, `Line tags level must be one of: ${TAG_LEVELS.join(", ")}.`);
    if (body.level === srv.lineTags.level) return lineTagsSnapshot();
    const was = srv.lineTags.level;
    srv.lineTags.level = body.level;
    emit("collab.line_tags", { level: body.level, tags: [] });
    // Turned on mid-call: the last few lines get a look straight away.
    if (was === "off") tagLines(srv.utterances.slice(-6), false);
    return lineTagsSnapshot();
  }

  function captureListening() {
    const loop = fx.devices.find((d) => d.is_loopback && d.is_default) || fx.devices[0];
    const mic = fx.devices.find((d) => !d.is_loopback && d.is_default);
    return {
      state: "listening", source: "wasapi", device_name: loop.name,
      loopback_device_name: loop.name, mic_device_name: mic?.name || null, mic_enabled: !!mic,
      started_at: new Date(clockBase).toISOString(),
    };
  }

  function newSession({ listening, t0 = 0 }) {
    session += 1;
    prefix = `s${session}-`;
    idx = 0;
    scriptT = t0;
    clockBase = Date.now() - t0 * 1000;
    counters = { tap: 0, req: 0, call: 0 };
    detected = { mode: "unknown", mode_confidence: 0 };
    detectedTone = { tone: "straight", tone_confidence: 0 };
    srv.utterances = [];
    srv.plays = [];
    srv.topic = null;
    srv.topics = [];
    srv.calls = [];
    srv.wrap = null;
    srv.prizes = { prizes: [], changed: [], utterance_id: null };
    srv.lineTags.tags = [];
    srv.capture = listening ? captureListening() : { state: "stopped", device_name: "" };
    running = listening;
    lastWall = performance.now();
  }

  function simulateReconnect(delay = 350) {
    handlers.onClose?.();
    setTimeout(() => handlers.onOpen?.(), delay);
  }

  function seedStress(n) {
    const utts = fx.timeline.filter((e) => e.topic === "transcript.utterance").map((e) => e.data);
    const plays = fx.timeline.filter((e) => e.topic === "collab.play").map((e) => e.data);
    const start = -600 - n * 2.5;
    for (let i = 0; i < n; i++) {
      const t = start + i * 2.5;
      const u = { ...clone(utts[i % utts.length]), id: `${prefix}x${i}`, timestamp: iso(t) };
      srv.utterances.push(u);
      if (i % 20 === 5) {
        const pl = clone(plays[Math.floor(i / 20) % plays.length]);
        Object.assign(pl, { id: `${prefix}xp${i}`, anchor_utterance_id: u.id, ts: iso(t + 2), quote: u.text.slice(0, 40) });
        srv.plays.push(pl);
      }
    }
  }

  function joinMidCall() {
    newSession({ listening: true, t0: fx.meta.join_at });
    if (stressN) seedStress(stressN);
    for (const ev of fx.prelude) fire(ev, ev.t, true);
    while (idx < fx.timeline.length && fx.timeline[idx].t <= scriptT) {
      fire(fx.timeline[idx], fx.timeline[idx].t, true);
      idx += 1;
    }
  }

  function tick() {
    const nowWall = performance.now();
    const dt = (nowWall - lastWall) / 1000;
    lastWall = nowWall;
    if (!running) return;
    scriptT += dt * speed;
    while (idx < fx.timeline.length && fx.timeline[idx].t <= scriptT) {
      fire(fx.timeline[idx], fx.timeline[idx].t);
      idx += 1;
    }
    if (idx >= fx.timeline.length && scriptT > fx.meta.duration + 16) {
      // Loop: a fresh call starts, the UI rebuilds through its reconnect path.
      newSession({ listening: true });
      simulateReconnect();
    }
  }
  setInterval(tick, 100);

  // ── Session wrap (collab.wrap) ────────────────────────────────────────────
  // The real tally lives in src/sophist/collab/wrap.py and needs 10 minutes;
  // the demo counts the script's own lines instead, so every quote and count
  // on the card is still true to what the demo said.

  function demoWrap() {
    const lines = srv.utterances.filter((u) => u.text && !isBackchannel(u.text));
    if (lines.length < 4) return null;
    const who = (u) => ({ speaker_label: u.speaker_label, display_name: u.display_name, is_user: !!u.is_user });
    const keyOf = (u) => (u.is_user ? "__user__" : u.speaker_label);
    const words = (t) => String(t).split(/\s+/).filter(Boolean).length;
    const per = new Map();
    for (const u of lines) {
      const p = per.get(keyOf(u)) || { u, words: 0, questions: 0 };
      p.words += words(u.text);
      if (u.text.trim().endsWith("?")) p.questions += 1;
      per.set(keyOf(u), p);
    }
    const top = (field) => [...per.values()].sort((a, b) => b[field] - a[field])[0];

    let best = null;
    lines.forEach((u, i) => {
      if (!u.text.trim().endsWith("?")) return;
      let answer = 0;
      for (const v of lines.slice(i + 1)) {
        if (keyOf(v) === keyOf(u)) break;
        answer += words(v.text);
      }
      if (!best || answer > best.value) best = { u, value: answer };
    });

    const secs = (a, b) => Math.round((Date.parse(b.timestamp) - Date.parse(a.timestamp)) / 1000);
    const row = (kind, u, value, extra = {}) => ({ kind, ...who(u), value, seconds: null, quote: null, utterance_id: null, ts: null, ...extra });
    const quote = (u, text = u.text) => ({ quote: snippet(text, 140), utterance_id: u.id, ts: u.timestamp });
    const words1 = top("words");
    const asker = top("questions");
    const last = lines[lines.length - 1];
    const picked = lines.filter((u) => keyOf(u) !== keyOf(words1.u)).sort((a, b) => words(b.text) - words(a.text))[0];

    const rows = [];
    const taken = new Set();
    const add = (r, u) => { if (r && !taken.has(keyOf(u)) && rows.length < 5) { taken.add(keyOf(u)); rows.push(r); } };
    if (best && best.value) add(row("best_question", best.u, best.value, quote(best.u)), best.u);
    add(row("most_words", words1.u, words1.words), words1.u);
    if (asker.questions > 1) add(row("most_questions", asker.u, asker.questions), asker.u);
    add(row("last_word", last, 0, quote(last)), last);

    // Longest quick back-and-forth between two people.
    let rally = null;
    let run = null;
    for (let i = 1; i < lines.length; i++) {
      const a = lines[i - 1];
      const b = lines[i];
      const pair = [keyOf(a), keyOf(b)].sort().join("|");
      if (keyOf(a) !== keyOf(b) && run && run.pair === pair) run.turns += 1;
      else run = keyOf(a) !== keyOf(b) ? { pair, a, b, turns: 2 } : null;
      if (run && (!rally || run.turns > rally.turns)) rally = { ...run };
    }
    const disagreement = rally && rally.turns >= 4 ? {
      a: who(rally.a), b: who(rally.b), turns: rally.turns, topic: srv.topic?.topic || "",
      good_sport: null, receipts: null, peacemaker: null,
    } : null;

    const started = srv.utterances[0];
    const ended = srv.utterances[srv.utterances.length - 1];
    return {
      base: {
        session_started: started.timestamp, session_ended: ended.timestamp,
        duration_s: Math.max(0, secs(started, ended)), topics: srv.topic ? 1 : 0,
        highlights: rows, disagreement, complete: false,
      },
      picked: picked ? row("line_picked_up", picked, 3, quote(picked)) : null,
    };
  }

  // Live prizes with thresholds scaled to a 4-minute demo (the real ones
  // in wrap.py assume a long hangout).
  function demoPrizes() {
    const lines = srv.utterances.filter((u) => u.text && !isBackchannel(u.text));
    const keyOf = (u) => (u.is_user ? "__user__" : u.speaker_label);
    const words = (t) => String(t).split(/\s+/).filter(Boolean).length;
    const per = new Map();
    let best = null;
    let ice = null;
    lines.forEach((u, i) => {
      const p = per.get(keyOf(u)) || { u, words: 0, questions: 0 };
      p.words += words(u.text);
      if (u.text.trim().endsWith("?")) {
        p.questions += 1;
        let answer = 0;
        let closed = false;
        for (const v of lines.slice(i + 1)) {
          if (keyOf(v) === keyOf(u)) { closed = true; break; }
          answer += words(v.text);
        }
        if (closed && answer >= 25 && (!best || answer > best.value)) best = { u, value: answer };
      }
      per.set(keyOf(u), p);
      if (i > 0) {
        const gap = (Date.parse(u.timestamp) - Date.parse(lines[i - 1].timestamp)) / 1000;
        if (gap >= 12 && (!ice || gap > ice.value)) ice = { u, value: Math.round(gap) };
      }
    });
    const prize = (kind, u, value, extra = {}) => ({
      kind, key: keyOf(u), speaker_label: u.speaker_label, display_name: u.display_name, is_user: !!u.is_user,
      value, seconds: null, quote: null, utterance_id: null, ts: null, ...extra,
    });
    const holder = new Map(srv.prizes.prizes.map((p) => [p.kind, p.key]));
    const top = (field, min, kind) => {
      const p = [...per.values()].sort((a, b) => b[field] - a[field])[0];
      if (!p || p[field] < min) return null;
      const held = per.get(holder.get(kind)); // you have to beat a prize to take it
      return held && held[field] === p[field] ? held : p;
    };
    const out = [];
    if (best) out.push(prize("best_question", best.u, best.value, { quote: snippet(best.u.text, 140), utterance_id: best.u.id, ts: best.u.timestamp }));
    const w = top("words", 60, "most_words");
    if (w) out.push(prize("most_words", w.u, w.words));
    const q = top("questions", 2, "most_questions");
    if (q) out.push(prize("most_questions", q.u, q.questions));
    if (ice) out.push(prize("icebreaker", ice.u, ice.value, { seconds: ice.value, quote: snippet(ice.u.text, 140), utterance_id: ice.u.id, ts: ice.u.timestamp }));
    return out;
  }

  function updatePrizes(uid, silent) {
    const prizes = demoPrizes();
    const before = new Map(srv.prizes.prizes.map((p) => [p.kind, p.key]));
    const changed = prizes.filter((p) => before.get(p.kind) !== p.key).map((p) => p.kind);
    if (!changed.length && prizes.length === before.size) {
      srv.prizes = { ...srv.prizes, prizes };
      return;
    }
    srv.prizes = { prizes, changed, utterance_id: uid };
    if (!silent) emit("collab.prizes", clone(srv.prizes));
  }

  function publishWrap() {
    const w = demoWrap();
    if (!w) return;
    const sess = session;
    srv.wrap = w.picked ? w.base : { ...w.base, complete: true };
    emit("collab.wrap", clone(srv.wrap));
    if (!w.picked) return;
    setTimeout(() => {
      if (sess !== session || running) return;
      const others = w.base.highlights.filter((h) => h.speaker_label !== w.picked.speaker_label || h.is_user !== w.picked.is_user);
      srv.wrap = { ...w.base, highlights: [w.picked, ...others].slice(0, 5), complete: true };
      emit("collab.wrap", clone(srv.wrap));
    }, 1500);
  }

  // ── REST: reads ───────────────────────────────────────────────────────────

  function ledger() {
    const pct = (arr, p) => (arr.length ? arr[Math.max(0, Math.ceil(p * arr.length) - 1)] : null);
    const lanes = {};
    let total = 0;
    for (const lane of ["fast", "deep"]) {
      const calls = srv.calls.filter((c) => c.lane === lane);
      const ms = calls.filter((c) => c.ok).map((c) => c.total_ms).sort((a, b) => a - b);
      const cost = calls.reduce((s, c) => s + (c.cost_usd || 0), 0);
      total += cost;
      lanes[lane] = { ...srv.settings[lane], calls: calls.length, p50_ms: pct(ms, 0.5), p95_ms: pct(ms, 0.95), cost_usd: +cost.toFixed(5) };
    }
    return { totals: { calls: srv.calls.length, cost_usd: +total.toFixed(5) }, lanes, recent: clone(srv.calls.slice(-50)) };
  }

  async function get(path) {
    await wait(40 + Math.random() * 80);
    const url = new URL(path, location.origin);
    const limit = Number(url.searchParams.get("limit")) || 0;
    const tail = (arr, n) => (stressN ? arr : arr.slice(-n));
    switch (url.pathname) {
      case "/api/state":
        return { collab: clone(srv.goal), topic: clone(srv.topic), topics: clone(srv.topics), capture: clone(srv.capture), version: "demo" };
      case "/api/collab/topic":
        return srv.topic ? clone(srv.topic) : {};
      case "/api/collab/plays":
        return { plays: clone(tail(srv.plays, limit || 50)) };
      case "/api/collab/utterances":
        return { utterances: clone(tail(srv.utterances, limit || 300)) };
      case "/api/collab/goal":
        return clone(srv.goal);
      case "/api/collab/wrap":
        return srv.wrap ? clone(srv.wrap) : {};
      case "/api/collab/prizes":
        return clone(srv.prizes);
      case "/api/collab/line_tags":
        return lineTagsSnapshot();
      case "/api/brain/settings":
        return clone(srv.settings);
      case "/api/keys":
        return { keys: clone(srv.keys) };
      case "/api/collab/lookups":
        return lookupsSnapshot();
      case "/api/privacy":
        return privacySnapshot();
      case "/api/settings/schema":
        return clone(srv.schema);
      case "/api/brain/ledger":
        return ledger();
      case "/api/devices":
        return { devices: clone(fx.devices) };
      case "/api/capture/apps":
        return { supported: true, reason: null, apps: [
          { exe: "Discord.exe", name: "Discord", pid: 4242, active: true },
          { exe: "chrome.exe", name: "chrome", pid: 5151, active: false },
        ] };
      case "/api/discord/state":
        return fakeDiscord ? clone(discordState) : { enabled: false };
      default:
        return null;
    }
  }

  // ── REST: writes ──────────────────────────────────────────────────────────

  function putGoal(body = {}) {
    if ("text" in body && body.text != null && typeof body.text !== "string") throw new ApiError(400, "Goal text must be a string.");
    if ("mode_override" in body && body.mode_override !== null && !MODES.includes(body.mode_override)) {
      throw new ApiError(400, `Unknown mode "${body.mode_override}". Use one of: ${MODES.join(", ")}.`);
    }
    if ("chattiness" in body && !CHATTINESS.includes(body.chattiness)) {
      throw new ApiError(400, `Chattiness must be quiet, normal, or chatty.`);
    }
    if ("tone_override" in body && body.tone_override !== null && !TONES.includes(body.tone_override)) {
      throw new ApiError(400, `Unknown tone "${body.tone_override}". Use one of: ${TONES.join(", ")}.`);
    }
    for (const k of ["text", "mode_override", "chattiness", "tone_override"]) if (k in body) srv.goal[k] = body[k];
    emit("collab.goal_changed", clone(srv.goal));
    if (("mode_override" in body || "tone_override" in body) && srv.topic) {
      const s = session;
      setTimeout(() => {
        if (s !== session || !srv.topic) return;
        const d = clone(srv.topic);
        d.beat_break = false;
        d.ts = iso(scriptT);
        if (srv.goal.mode_override) Object.assign(d, { mode: srv.goal.mode_override, mode_confidence: 1, mode_source: "user" });
        else Object.assign(d, detected, { mode_source: "auto" });
        if (srv.goal.tone_override) Object.assign(d, { tone: srv.goal.tone_override, tone_confidence: 1, tone_source: "user" });
        else Object.assign(d, detectedTone, { tone_source: "auto" });
        srv.topic = d;
        emit("collab.topic", d);
      }, 500);
    }
    return clone(srv.goal);
  }

  function putSettings(body = {}) {
    const next = clone(srv.settings);
    if ("cloud_transcript_consent" in body) next.cloud_transcript_consent = !!body.cloud_transcript_consent;
    if (body.jev && next.jev) {
      if (body.jev.enabled && !next.cloud_transcript_consent) throw new ApiError(400, "Tick 'send transcript text to cloud models' first.");
      if (body.jev.enabled && !next.jev.available) throw new ApiError(400, next.jev.reason || "TypeSafe Jev is not available.");
      next.jev = { ...next.jev, enabled: !!body.jev.enabled };
    }
    if (next.jev && !next.cloud_transcript_consent) next.jev = { ...next.jev, enabled: false };
    for (const lane of ["fast", "deep"]) {
      if (!body[lane]) continue;
      const { provider, model } = body[lane];
      const prov = next.providers.find((p) => p.id === provider);
      if (!prov) throw new ApiError(400, `Unknown provider "${provider}" for the ${lane} lane.`);
      if (!prov.available) throw new ApiError(400, prov.reason || `${prov.label} is not available.`);
      if (!model || !String(model).trim()) throw new ApiError(400, `Pick a model for the ${lane} lane.`);
      next[lane] = { provider, model: String(model).trim() };
    }
    if (!next.cloud_transcript_consent) {
      for (const lane of ["fast", "deep"]) {
        const prov = next.providers.find((p) => p.id === next[lane].provider);
        if (!prov?.cloud) continue;
        if (body[lane]) throw new ApiError(400, "Tick 'send transcript text to cloud models' first.");
        throw new ApiError(400, `Switch the ${lane} lane to Local (Ollama) before turning off cloud consent.`);
      }
    }
    srv.settings = next;
    emit("brain.settings_changed", clone(next));
    return clone(next);
  }

  function quoteFor(anchor, text) {
    if (text) {
      const q = text.slice(0, 80);
      if (anchor?.text.includes(q)) return q;
      const hit = srv.utterances.find((u) => u.text.includes(q));
      if (hit) return q;
    }
    if (!anchor) return "";
    const t = anchor.text;
    if (t.length <= 80) return t;
    const cut = t.lastIndexOf(" ", 80);
    return t.slice(0, cut > 20 ? cut : 80);
  }

  function pickResponse(action, anchorBase, text) {
    if (action === "followup") {
      return {
        kind: "answer", source: "model", latency_ms: 2600, title: text,
        body: "The card rests on the quoted line; nothing said since contradicts it.\nNo passage settles it further — treat it as the speaker's claim, not an established fact.\nIf it matters, ask them for the number they are basing it on.",
      };
    }
    const spec = fx.actions[action];
    if (action === "explain") {
      if (!text) return spec.noText;
      const lower = text.toLowerCase();
      const key = Object.keys(spec.byText).find((k) => lower.includes(k));
      return key ? { latency_ms: 3400, ...spec.byText[key] } : spec.default;
    }
    if (action === "catch_up") {
      const have = new Set(srv.utterances.map((u) => u.id.slice(prefix.length)));
      const entry = [...spec.byAfter].reverse().find((e) => have.has(e.after));
      return entry ? { kind: "catchup", source: "model", ...entry } : { error: "Nothing to catch up on yet. Give it a few lines.", latency_ms: 400 };
    }
    return spec.byAnchor[anchorBase] || spec.default;
  }

  function act(body = {}) {
    if (!ACTIONS.includes(body.action)) throw new ApiError(400, `Unknown action "${body.action}".`);
    const latest = srv.utterances.at(-1);
    if (!latest) throw new ApiError(400, "Nothing to work on yet. Wait for someone to speak.");
    let anchor = latest;
    let parent = null;
    if (body.action === "followup") {
      parent = srv.plays.find((p) => p.id === body.play_id) || null;
      if (!parent) throw new ApiError(400, "That card is no longer in memory; open a more recent one.");
      if (!body.text || !String(body.text).trim()) throw new ApiError(400, "Type a question about the card first.");
      anchor = srv.utterances.find((u) => u.id === parent.anchor_utterance_id) || latest;
    } else if (body.anchor_utterance_id) {
      anchor = srv.utterances.find((u) => u.id === body.anchor_utterance_id);
      if (!anchor) throw new ApiError(400, "That line is no longer in the buffer. Tap a more recent one.");
    }
    if (body.action === "catch_up") anchor = latest;
    counters.req += 1;
    const requestId = `${prefix}r${counters.req}`;
    const text = typeof body.text === "string" && body.text.trim() ? body.text.trim() : null;
    // respond with no line and no text chimes in on the topic (no quote).
    const onTopic = body.action === "respond" && !body.anchor_utterance_id && !text;
    runAct(body.action, anchor, text, requestId, parent, onTopic);
    return { request_id: requestId };
  }

  function runAct(action, anchor, text, requestId, parent = null, onTopic = false) {
    const s = session;
    const spec = action === "followup" ? FOLLOWUP_SPEC : fx.actions[action];
    const resp = onTopic ? spec.topic : pickResponse(action, anchor.id.slice(prefix.length), text);
    const snip = snippet(text || anchor.text, 40);
    const fill = (str) => String(str || "").replaceAll("{snippet}", snip);
    const total = Math.max(600, (resp.latency_ms || 4500) / 2); // tap work runs at 2x so "running" is visible
    const state = (st, message) => emit("brain.act_state", {
      request_id: requestId, action, anchor_utterance_id: anchor.id, state: st, message, ts: iso(scriptT),
    });
    const later = (ms, fn) => setTimeout(() => { if (s === session) fn(); }, ms);

    later(150, () => state("running", fill(spec.steps[0])));
    if (spec.steps[1] && !resp.error) later(150 + total * 0.45, () => state("running", fill(spec.steps[1])));
    later(total, () => {
      if (resp.error) {
        state("error", resp.error);
        return;
      }
      const inTok = 2400 + Math.round(Math.random() * 1200);
      const outTok = 220 + Math.round(Math.random() * 180);
      const cost = costFor("deep", inTok, outTok);
      counters.call += 1;
      const call = {
        id: `${prefix}tc${counters.call}`, lane: "deep", action, ...srv.settings.deep,
        input_tokens: inTok, output_tokens: outTok, ttft_ms: Math.round(resp.latency_ms * 0.2),
        total_ms: resp.latency_ms, cost_usd: cost, ok: true, error: null, ts: iso(scriptT),
      };
      record("brain.call", call);
      emit("brain.call", call);
      counters.tap += 1;
      const play = {
        id: `${prefix}t${counters.tap}`, kind: resp.kind || ACTION_KIND[action], title: fill(resp.title), body: fill(resp.body),
        quote: action === "catch_up" || onTopic ? "" : parent ? parent.quote : quoteFor(anchor, text), anchor_utterance_id: anchor.id,
        source: resp.source || "model", url: resp.url || null, verdict: resp.verdict || null,
        origin: "tap", request_id: requestId, lane: "deep", ...srv.settings.deep,
        latency_ms: resp.latency_ms, cost_usd: cost, parent_id: parent ? parent.id : null, ts: iso(scriptT),
      };
      record("collab.play", play);
      emit("collab.play", play);
      state("done", "Done");
    });
  }

  function captureStart(body = {}) {
    const loopIdx = body.loopback_device_index ?? null;
    const micIdx = body.mic_device_index ?? null;
    const loop = loopIdx == null ? fx.devices.find((d) => d.is_loopback && d.is_default) : fx.devices.find((d) => d.is_loopback && d.index === loopIdx);
    if (!loop) throw new ApiError(400, `Loopback device ${loopIdx} not found. Pick another source in Settings.`);
    const mic = micIdx == null ? null : fx.devices.find((d) => !d.is_loopback && d.index === micIdx);
    if (micIdx != null && !mic) throw new ApiError(400, `Microphone ${micIdx} not found. Pick another one in Settings.`);
    const app = body.app || null;
    const appLabel = app && app.replace(/\.exe$/i, "");
    if (srv.capture.state !== "listening") {
      if (idx === 0 && scriptT === 0) clockBase = Date.now();
      srv.capture = {
        ...captureListening(), device_name: appLabel || loop.name, loopback_device_name: appLabel || loop.name,
        mic_device_name: mic?.name || null, mic_enabled: !!mic, app,
      };
      running = true;
      lastWall = performance.now();
      emit("capture.state", clone(srv.capture));
    }
    return { ok: true, source: "wasapi" };
  }

  const SOURCE_INFO = {
    notes: ["Your notes", "Markdown files in a folder on this PC."],
    wikipedia: ["Wikipedia", "Looks up names and terms on Wikipedia."],
    web: ["Web", "Web search."],
  };

  function lookupsSnapshot() {
    const L = srv.lookups;
    return {
      sources: Object.entries(SOURCE_INFO).map(([id, [label, hint]]) => ({
        id, label, hint,
        enabled: L.sources.includes(id) && (id !== "notes" || !!L.notes_path),
        available: id !== "notes" || !!L.notes_path,
        reason: id === "notes" && !L.notes_path ? "Pick a notes folder first." : null,
      })),
      notes: { path: L.notes_path, state: L.notes_path ? L.notes_state : "off", files: L.notes_state === "ready" ? 38 : 0, passages: L.notes_state === "ready" ? 412 : 0, error: null },
      lookup_budget_per_minute: L.budget,
      glossary: [...L.glossary],
    };
  }

  function putLookups(body = {}) {
    const L = srv.lookups;
    if ("notes_path" in body) {
      const p = body.notes_path;
      if (p && p.includes("missing")) throw new ApiError(400, `${p} isn't a folder on this PC. Copy the path from File Explorer's address bar.`);
      if (p && !/^[A-Za-z]:\\/.test(p)) throw new ApiError(400, String.raw`Use the full folder path, like C:\Users\you\Documents\Notes.`);
      if (p && p !== L.notes_path) {
        L.notes_state = "indexing";
        setTimeout(() => { L.notes_state = "ready"; }, 2200);
        if (!L.sources.includes("notes") && !body.sources) L.sources = ["notes", ...L.sources];
      }
      if (!p) L.sources = L.sources.filter((s) => s !== "notes");
      L.notes_path = p || null;
    }
    if (body.sources) {
      if (body.sources.includes("notes") && !L.notes_path) throw new ApiError(400, "Pick a notes folder before turning on your notes.");
      L.sources = [...body.sources];
    }
    if ("lookup_budget_per_minute" in body) {
      const n = body.lookup_budget_per_minute;
      if (!Number.isInteger(n) || n < 1 || n > 60) throw new ApiError(400, "Look-ups per minute must be a whole number from 1 to 60.");
      L.budget = n;
    }
    if (body.glossary) {
      const seen = new Set();
      L.glossary = body.glossary.map((t) => t.trim()).filter((t) => t && !seen.has(t.toLowerCase()) && seen.add(t.toLowerCase()));
    }
    return lookupsSnapshot();
  }

  // Same rules as the server: range and choice checks, live fields apply
  // now, the rest wait for a restart; reset goes back to the default here
  // (the demo has no config.yaml).
  function patchSchema(body = {}) {
    const fields = srv.schema.groups.flatMap((g) => g.fields);
    const find = (path) => {
      const f = fields.find((x) => x.path === path);
      if (!f) throw new ApiError(400, `${path} can't be changed from Settings.`);
      return f;
    };
    const next = [];
    for (const [path, raw] of Object.entries(body.set || {})) {
      const f = find(path);
      let v = raw;
      if (f.type === "int" || f.type === "float") {
        if (v === null && f.nullable) { next.push([f, null]); continue; }
        v = Number(v);
        if (!Number.isFinite(v) || (f.type === "int" && !Number.isInteger(v))) throw new ApiError(400, `${f.label} must be ${f.type === "int" ? "a whole number" : "a number"}.`);
        if (f.min != null && v < f.min) throw new ApiError(400, `${f.label} must be at least ${f.min}.`);
        if (f.max != null && v > f.max) throw new ApiError(400, `${f.label} must be at most ${f.max}.`);
      }
      if (f.type === "choice" && !f.choices.includes(v)) throw new ApiError(400, `${f.label} must be one of: ${f.choices.join(", ")}.`);
      next.push([f, v]);
    }
    for (const path of body.reset || []) next.push([find(path), undefined]);
    for (const [f, v] of next) {
      const reset = v === undefined;
      f.value = reset ? f.default : v;
      f.saved = !reset;
      f.restart_pending = !f.live && f.value !== f.default;
    }
    srv.schema.restart_pending = fields.filter((f) => f.restart_pending).map((f) => f.path).sort();
    return clone(srv.schema);
  }

  function privacySnapshot() {
    return { ...clone(srv.privacy), recording_now: srv.capture.state === "listening" && srv.privacy.recording_enabled };
  }

  function putPrivacy(body = {}) {
    if (typeof body.recording_enabled === "boolean") srv.privacy.recording_enabled = body.recording_enabled;
    if (Number.isInteger(body.retention_days)) srv.privacy.retention_days = body.retention_days;
    return privacySnapshot();
  }

  function forget() {
    const now = privacySnapshot().recording_now;
    const deleted = srv.privacy.sessions.count - (now ? 1 : 0);
    srv.privacy.sessions = now
      ? { count: 1, oldest: srv.privacy.sessions.newest, newest: srv.privacy.sessions.newest, bytes: 24_000 }
      : { count: 0, oldest: null, newest: null, bytes: 0 };
    return { deleted, failed: 0, kept_current: now, ...privacySnapshot() };
  }

  // The provider a key unlocks, so saving or removing it flips availability
  // the way the real server's brain.settings_changed does.
  const KEY_PROVIDER = { OPENROUTER_API_KEY: "openrouter", OPENAI_API_KEY: "openai" };

  function setKey(name, method, body) {
    const k = srv.keys.find((x) => x.name === name);
    if (!k) throw new ApiError(404, `Sophist doesn't use a key called ${name}.`);
    if (method === "PUT") {
      const value = String(body?.value || "").trim();
      if (!value || /\s/.test(value)) throw new ApiError(400, "Paste the whole key, with no spaces or line breaks.");
      if (value.startsWith("bad")) throw new ApiError(400, `${k.label} didn't accept this key. Check you copied all of it, or make a new one at ${k.url}.`);
      Object.assign(k, { source: "saved", hint: value.length > 8 ? `…${value.slice(-4)}` : "…" });
    } else if (k.source === "saved") {
      Object.assign(k, name === "OPENROUTER_API_KEY" ? { source: "env", hint: "…7f2c" }
        : name === "HF_TOKEN" ? { source: "config", hint: "…9aQe" } : { source: null, hint: null });
    }
    const prov = providerOf(KEY_PROVIDER[name]);
    if (prov) {
      prov.available = !!k.source;
      prov.reason = k.source ? null : `Add your ${k.label} key in Settings → Keys (or set the ${name} environment variable).`;
      emit("brain.settings_changed", clone(srv.settings));
    }
    return method === "PUT" ? { ...clone(k), verified: true } : clone(k);
  }

  async function send(method, path, body) {
    await wait(90 + Math.random() * 120);
    const pathname = new URL(path, location.origin).pathname;
    if (pathname.startsWith("/api/keys/") && (method === "PUT" || method === "DELETE")) {
      await wait(500);  // the real server checks the key with the provider
      return setKey(decodeURIComponent(pathname.slice("/api/keys/".length)), method, body);
    }
    const key = `${method} ${pathname}`;
    switch (key) {
      case "PUT /api/collab/goal":
        return putGoal(body);
      case "PUT /api/brain/settings":
        return putSettings(body);
      case "PUT /api/collab/lookups":
        return putLookups(body);
      case "PUT /api/collab/line_tags":
        return putLineTags(body);
      case "PUT /api/privacy":
        return putPrivacy(body);
      case "PATCH /api/settings":
        return patchSchema(body);
      case "POST /api/privacy/forget":
        return forget();
      case "POST /api/privacy/open-folder":
        toast("Demo: this would open the sessions folder in File Explorer.");
        return null;
      case "POST /api/brain/act":
        return act(body);
      case "POST /api/collab/feedback":
        if (!body?.play_id || !VOTES.includes(body.vote)) throw new ApiError(400, "Feedback needs play_id and a vote of up, down, pin, or dismiss.");
        return null;
      case "POST /api/capture/start":
        return captureStart(body);
      case "POST /api/capture/stop":
        running = false;
        srv.capture = { state: "stopped", device_name: "" };
        emit("capture.state", clone(srv.capture));
        publishWrap();
        return { ok: true };
      default:
        throw new ApiError(404, "Not available in demo mode.");
    }
  }

  // ── Boot ──────────────────────────────────────────────────────────────────

  if (params.get("join") === "1" || stressN) joinMidCall();
  else newSession({ listening: false });

  return {
    kind: "demo",
    now: () => clockBase + scriptT * 1000,
    get,
    send,
    connect(h) {
      handlers = h;
      setTimeout(() => handlers.onOpen?.(), 120);
    },
    demo: {
      title: fx.meta.title,
      speed,
      restart() { newSession({ listening: false }); simulateReconnect(); },
      joinMidCall() { joinMidCall(); simulateReconnect(); },
    },
  };
}
