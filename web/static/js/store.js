// Client-side state. Everything here is re-derivable from the REST ring
// buffers (reset) plus the live event stream (apply). Renderers subscribe
// with store.on(type, fn) and update the DOM incrementally.
//
// Emitted types: reset, utterance, topic, play, act, ledger, settings, goal,
// capture, speaker, error, connection, pins, devices, ui

import { storageGet, storageSet, tsMs } from "./dom.js";
import { resolvePseudonyms } from "./logic/recap.js";
import { historyFromSnapshot, pushTopic } from "./logic/topics.js";

const PIN_PREFIX = "sophist:pins:";
// A beat is one paragraph. Past this many words the next line starts a new
// paragraph (same speaker, no name repeated), so long monologues stay readable.
const PARAGRAPH_WORDS = 60;
const SESSION_KEY = "sophist:session";

function laneBlank() {
  return { provider: null, model: null, calls: 0, cost: 0, samples: [], p50: null, p95: null };
}

function percentile(sorted, p) {
  if (!sorted.length) return null;
  return sorted[Math.max(0, Math.ceil(p * sorted.length) - 1)];
}

export function createStore() {
  const listeners = new Map();

  const store = {
    // conversation
    utterances: [],
    uttById: new Map(),
    beats: [],
    beatById: new Map(),
    uttToBeat: new Map(),
    speakerIndex: new Map(),
    // speaker_label → latest display name. Outlives the utterance ring, so a
    // quiet speaker keeps their name in the recap and on cards.
    names: new Map(),
    // Brain pseudonym ("Speaker A") → speaker_label, merged from every topic
    // and play; reset when a new capture session starts (the server resets too).
    pseudonyms: new Map(),
    breaks: new Map(), // anchor utterance id → topic payload with beat_break

    // brain
    plays: new Map(),
    playOrder: [],
    children: new Map(), // parent play id → [answer play ids], oldest first
    topic: null,
    topicHistory: [], // this session's subjects, oldest first (logic/topics.js)
    wrap: null, // latest collab.wrap (end-of-session highlights) or null
    prizes: { prizes: [], changed: [] }, // latest collab.prizes (live prize holders)
    acts: new Map(),
    ledger: { calls: 0, cost: 0, lanes: { fast: laneBlank(), deep: laneBlank() }, recent: [] },
    settings: null,
    goal: { text: "", mode_override: null, chattiness: "normal", tone_override: null },

    // session / connection
    capture: { state: "stopped" },
    devices: null,
    // GET /api/capture/apps: {supported, reason, apps}; null until loaded.
    apps: null,
    connection: "connecting",
    loadedMidSession: false,
    joinedAfter: null, // {uttId, ts}: the last line before this page opened mid-call
    sessionKey: null,
    rebuilding: true,

    // per-viewer UI state (survives rebuilds)
    ui: {
      expanded: new Set(),
      revealed: new Set(),
      showAllBeats: new Set(),
      dismissed: new Set(),
      votes: new Map(),
    },
    pins: [],

    on(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    emit(type, payload) {
      for (const fn of listeners.get(type) || []) {
        try { fn(payload); } catch (e) { console.error(`[store] ${type} listener failed`, e); }
      }
    },

    get isListening() {
      return store.capture?.state === "listening";
    },

    // ── Snapshot (reconnect) ──────────────────────────────────────────────
    reset(snap) {
      const prevIds = store.uttById;
      store.utterances = [];
      store.uttById = new Map();
      store.beats = [];
      store.beatById = new Map();
      store.uttToBeat = new Map();
      store.plays = new Map();
      store.playOrder = [];
      store.children = new Map();
      store.acts = new Map();

      const utts = snap.utterances || [];
      // Keep earlier topic dividers only if this is the same session (ids overlap).
      if (!utts.length || !prevIds.has(utts[0].id)) store.breaks = new Map();

      if (snap.capture) store.capture = snap.capture;
      if (snap.goal) store.goal = { ...store.goal, ...snap.goal };
      store.settings = snap.settings || store.settings;
      store.topic = snap.topic && snap.topic.topic ? snap.topic : null;
      store.topicHistory = historyFromSnapshot(snap.topics, store.topic);
      mergePseudonyms(snap.topic?.speakers);
      store.wrap = !store.isListening && snap.wrap?.highlights?.length ? snap.wrap : null;
      store.prizes = { prizes: snap.prizes?.prizes || [], changed: [] };
      if (store.topic?.beat_break && store.topic.anchor_utterance_id) store.breaks.set(store.topic.anchor_utterance_id, store.topic);
      // The server's topic list brings back every divider after a reload.
      for (const t of store.topicHistory) {
        if (t.beat_break && t.anchor_utterance_id && !store.breaks.has(t.anchor_utterance_id)) store.breaks.set(t.anchor_utterance_id, t);
      }

      // "Joined late" only counts for a fresh page load, not for a WS blip.
      if (snap.initial) {
        store.loadedMidSession = store.isListening && utts.length > 0;
        store.joinedAfter = store.loadedMidSession
          ? { uttId: utts[utts.length - 1].id, ts: new Date().toISOString() }
          : null;
      }

      // Interleave by time so a card closes the paragraph it landed in, the
      // same way it did live.
      const plays = [...(snap.plays || [])].sort((a, b) => (tsMs(a.ts) || 0) - (tsMs(b.ts) || 0));
      let pi = 0;
      for (const u of utts) {
        const ut = tsMs(u.timestamp);
        while (pi < plays.length && !Number.isNaN(ut) && tsMs(plays[pi].ts) <= ut) {
          if (!plays[pi].parent_id) store.sealBeatOf(plays[pi].anchor_utterance_id);
          addPlay(plays[pi++]);
        }
        addUtterance(u);
      }
      while (pi < plays.length) addPlay(plays[pi++]);
      if (store.joinedAfter && !store.uttById.has(store.joinedAfter.uttId)) store.joinedAfter = null;
      loadLedger(snap.ledger);

      resolveSession();
      store.emit("reset");
    },

    // ── Live events ───────────────────────────────────────────────────────
    apply(topic, d) {
      switch (topic) {
        case "transcript.utterance": {
          if (!d.id || store.uttById.has(d.id)) return;
          const r = addUtterance(d);
          store.emit("utterance", r);
          break;
        }
        case "collab.topic": {
          if (!d.topic) return;
          store.topic = d;
          store.topicHistory = pushTopic(store.topicHistory, d).history;
          mergePseudonyms(d.speakers);
          if (d.beat_break && d.anchor_utterance_id && !store.breaks.has(d.anchor_utterance_id)) {
            store.breaks.set(d.anchor_utterance_id, d);
            const split = splitBeatAt(d.anchor_utterance_id);
            if (split) store.emit("split", split);
          }
          store.emit("topic", d);
          break;
        }
        case "collab.play": {
          if (!d.id) return;
          const isNew = !store.plays.has(d.id);
          addPlay(d);
          store.emit("play", { play: store.plays.get(d.id), isNew });
          break;
        }
        case "brain.act_state": {
          if (!d.request_id) return;
          store.acts.set(d.request_id, { ...(store.acts.get(d.request_id) || {}), ...d });
          store.emit("act", store.acts.get(d.request_id));
          break;
        }
        case "brain.call":
          addCall(d);
          store.emit("ledger");
          break;
        case "collab.goal_changed":
          store.goal = { ...store.goal, ...d };
          store.emit("goal");
          break;
        case "brain.settings_changed":
          store.settings = d;
          store.emit("settings");
          break;
        case "capture.state": {
          const was = store.capture?.state;
          store.capture = { ...d };
          if (d.state === "listening" && was !== "listening") {
            startNewSession(d.started_at || new Date().toISOString());
            if (store.wrap) {
              store.wrap = null;
              store.emit("wrap", null);
            }
            if (store.prizes.prizes.length) {
              store.prizes = { prizes: [], changed: [] };
              store.emit("prizes", store.prizes);
            }
          }
          store.emit("capture");
          break;
        }
        case "speaker.renamed": {
          for (const u of store.utterances) if (u.speaker_label === d.speaker_label) u.display_name = d.display_name;
          if (d.speaker_label && d.display_name) store.names.set(d.speaker_label, d.display_name);
          store.emit("speaker", d);
          break;
        }
        case "speaker.merged": {
          for (const u of store.utterances) {
            if (u.speaker_label !== d.src_label) continue;
            u.speaker_label = d.dst_label;
            if (d.dst_display) u.display_name = d.dst_display;
          }
          if (d.dst_label && d.dst_display) store.names.set(d.dst_label, d.dst_display);
          // Recap text written before the merge says src's pseudonym.
          for (const [pseudonym, label] of store.pseudonyms) if (label === d.src_label) store.pseudonyms.set(pseudonym, d.dst_label);
          for (const b of store.beats) {
            if (b.speaker === d.src_label) b.speaker = d.dst_label;
            if (b.label === d.src_label) b.label = d.dst_label;
          }
          store.emit("speaker", d);
          break;
        }
        case "collab.prizes":
          store.prizes = { prizes: Array.isArray(d?.prizes) ? d.prizes : [], changed: Array.isArray(d?.changed) ? d.changed : [] };
          store.emit("prizes", store.prizes);
          break;
        case "collab.line_tags":
          // Owned by linetags.js; the store only routes it.
          store.emit("line_tags", d);
          break;
        case "collab.wrap":
          store.wrap = d?.highlights?.length ? d : null;
          store.emit("wrap", store.wrap);
          break;
        case "error":
          store.emit("error", d);
          break;
        default:
          break;
      }
    },

    setConnection(state) {
      store.connection = state;
      store.emit("connection", state);
    },

    speakerName(u) {
      if (!u) return "";
      if (u.is_user) return "You";
      return u.display_name || String(u.speaker_label || "Unknown").replace(/^Speaker_/, "Speaker ");
    },

    speakerColor(label, isUser) {
      if (isUser) return "var(--spk-user)";
      if (!store.speakerIndex.has(label)) store.speakerIndex.set(label, store.speakerIndex.size);
      return `var(--spk-${store.speakerIndex.get(label) % 6})`;
    },

    beatOfUtterance(id) {
      return store.uttToBeat.get(id) || null;
    },

    lastNonUserUtterance() {
      for (let i = store.utterances.length - 1; i >= 0; i--) if (!store.utterances[i].is_user) return store.utterances[i];
      return null;
    },

    // Close the paragraph holding this utterance (or the latest one) so the
    // next line starts below whatever was just attached to it. Without this,
    // a card or a "Looking up…" line under a long monologue sits at the
    // bottom while new words land above it, and the transcript looks frozen.
    sealBeatOf(uttId) {
      const last = store.beats[store.beats.length - 1];
      const beat = (uttId && store.uttToBeat.get(uttId)) || last;
      if (beat && beat === last) beat.sealed = true;
    },

    // The brain only ever sees "Speaker A" / "You"; the topic payload maps
    // each pseudonym back to a speaker_label so quotes can show real names.
    resolveSpeaker(who) {
      const w = String(who || "").trim();
      if (!w) return "";
      if (w === "You") return "You";
      const label = store.pseudonyms.get(w) || store.topic?.speakers?.[w];
      if (!label) return w;
      return store.names.get(label) || w;
    },

    // Any text from the brain, with "Speaker A" swapped for the real name.
    resolveText(text) {
      return resolvePseudonyms(text, (w) => store.resolveSpeaker(w));
    },

    // Latest summary points as [{who, text}], names resolved.
    gistPoints() {
      const raw = Array.isArray(store.topic?.gist) ? store.topic.gist.filter(Boolean) : [];
      return raw.map((s) => {
        const m = /^([^:]{1,24}):\s*(.+)$/.exec(s);
        return m ? { who: store.resolveSpeaker(m[1]), text: m[2] } : { who: "", text: s };
      });
    },

    // Latest recap quotes as [{who, quote}], names resolved.
    catchupQuotes() {
      const raw = Array.isArray(store.topic?.catchup) ? store.topic.catchup.filter(Boolean) : [];
      return raw.map((s) => {
        const m = /^(.*?):\s*["“](.*)["”]\s*$/.exec(s);
        if (m) return { who: store.resolveSpeaker(m[1]), quote: m[2] };
        return { who: "", quote: String(s).replace(/^["“]|["”]$/g, "") };
      });
    },

    childrenOf(playId) {
      return (store.children.get(playId) || []).map((id) => store.plays.get(id)).filter(Boolean);
    },

    // ── Pins ──────────────────────────────────────────────────────────────
    isPinned(id) {
      return store.pins.some((p) => p.id === id);
    },
    pin(item) {
      if (store.isPinned(item.id)) return;
      store.pins.push({ ...item, pinned_at: new Date().toISOString() });
      savePins();
    },
    unpin(id) {
      store.pins = store.pins.filter((p) => p.id !== id);
      savePins();
    },
  };

  // ── Internals ─────────────────────────────────────────────────────────────

  function speakerKey(u) {
    return u.is_user ? "__user__" : (u.speaker_label || u.display_name || "unknown");
  }

  function mergePseudonyms(speakers) {
    if (!speakers || typeof speakers !== "object") return;
    for (const [pseudonym, label] of Object.entries(speakers)) if (label) store.pseudonyms.set(pseudonym, label);
  }

  function addUtterance(u) {
    store.utterances.push(u);
    if (!u.is_user && u.speaker_label && u.display_name) store.names.set(u.speaker_label, u.display_name);
    store.uttById.set(u.id, u);
    const key = speakerKey(u);
    const last = store.beats[store.beats.length - 1];
    let beat;
    let isNewBeat = false;
    const words = String(u.text || "").split(/\s+/).filter(Boolean).length;
    const lastUttId = last ? last.uttIds[last.uttIds.length - 1] : null;
    if (last && last.speaker === key && !last.sealed && last.words < PARAGRAPH_WORDS
        && !store.breaks.has(u.id) && lastUttId !== store.joinedAfter?.uttId) {
      beat = last;
      beat.uttIds.push(u.id);
      beat.words += words;
    } else {
      beat = { id: `b-${u.id}`, speaker: key, label: u.speaker_label, isUser: !!u.is_user, source: u.source || "loopback", uttIds: [u.id], ts: u.timestamp, words, sealed: false };
      store.beats.push(beat);
      store.beatById.set(beat.id, beat);
      isNewBeat = true;
    }
    store.uttToBeat.set(u.id, beat);
    return { utt: u, beat, isNewBeat };
  }

  // A topic break that lands mid-beat splits the beat so the divider sits
  // right before the anchor utterance.
  function splitBeatAt(uttId) {
    const beat = store.uttToBeat.get(uttId);
    if (!beat) return null;
    const i = beat.uttIds.indexOf(uttId);
    if (i <= 0) return null;
    const u = store.uttById.get(uttId);
    const moved = beat.uttIds.splice(i);
    const next = { id: `b-${uttId}`, speaker: beat.speaker, label: beat.label, isUser: beat.isUser, source: beat.source, uttIds: moved, ts: u?.timestamp, words: beat.words, sealed: beat.sealed };
    store.beats.splice(store.beats.indexOf(beat) + 1, 0, next);
    store.beatById.set(next.id, next);
    for (const id of moved) store.uttToBeat.set(id, next);
    return { from: beat, to: next };
  }

  function addPlay(p) {
    mergePseudonyms(p.speakers);
    const isNew = !store.plays.has(p.id);
    if (isNew) store.playOrder.push(p.id);
    store.plays.set(p.id, p);
    if (isNew && p.parent_id) {
      if (!store.children.has(p.parent_id)) store.children.set(p.parent_id, []);
      store.children.get(p.parent_id).push(p.id);
    }
    if (store.playOrder.length > 400) {
      const drop = store.playOrder.shift();
      const gone = store.plays.get(drop);
      store.plays.delete(drop);
      if (gone?.parent_id) store.children.set(gone.parent_id, (store.children.get(gone.parent_id) || []).filter((id) => id !== drop));
    }
  }

  function loadLedger(j) {
    const L = { calls: 0, cost: 0, lanes: { fast: laneBlank(), deep: laneBlank() }, recent: [] };
    if (j) {
      L.calls = j.totals?.calls || 0;
      L.cost = j.totals?.cost_usd || 0;
      for (const [name, lane] of Object.entries(j.lanes || {})) {
        L.lanes[name] = {
          ...laneBlank(), provider: lane.provider, model: lane.model, calls: lane.calls || 0,
          cost: lane.cost_usd || 0, p50: lane.p50_ms ?? null, p95: lane.p95_ms ?? null,
        };
      }
      L.recent = (j.recent || []).slice(-50);
      for (const c of L.recent) {
        const lane = L.lanes[c.lane];
        if (lane && c.ok !== false && c.total_ms != null) lane.samples.push(c.total_ms);
      }
      // Recent rows give us samples for live percentiles; the server's p50/p95
      // stay authoritative until we have our own rows to replace them.
      for (const lane of Object.values(L.lanes)) lane.fromServer = lane.p50 != null;
    }
    store.ledger = L;
  }

  function addCall(c) {
    const L = store.ledger;
    if (c.id && L.recent.some((r) => r.id === c.id)) return; // already in the snapshot
    L.calls += 1;
    L.cost += c.cost_usd || 0;
    if (!L.lanes[c.lane]) L.lanes[c.lane] = laneBlank();
    const lane = L.lanes[c.lane];
    lane.calls += 1;
    lane.cost += c.cost_usd || 0;
    lane.provider = c.provider;
    lane.model = c.model;
    if (c.ok !== false && c.total_ms != null) {
      lane.samples.push(c.total_ms);
      if (lane.samples.length > 200) lane.samples.shift();
      const sorted = [...lane.samples].sort((a, b) => a - b);
      if (!lane.fromServer || lane.samples.length >= 20) {
        lane.p50 = percentile(sorted, 0.5);
        lane.p95 = percentile(sorted, 0.95);
        lane.fromServer = false;
      }
    }
    L.recent.push(c);
    if (L.recent.length > 50) L.recent.shift();
  }

  // Pins live in localStorage, keyed by the capture session's start time.
  function resolveSession() {
    const saved = storageGet(SESSION_KEY);
    const started = store.capture?.started_at;
    let key = started || saved?.key || null;
    if (!key) {
      const first = store.utterances[0];
      key = first?.timestamp || (store.isListening ? new Date().toISOString() : "idle");
    }
    setSession(key);
  }

  function startNewSession(key) {
    store.joinedAfter = null;
    store.pseudonyms.clear();
    setSession(key);
  }

  function setSession(key) {
    if (store.sessionKey === key) return;
    store.sessionKey = key;
    storageSet(SESSION_KEY, { key });
    store.pins = storageGet(PIN_PREFIX + key, []) || [];
    store.emit("pins");
  }

  function savePins() {
    storageSet(PIN_PREFIX + store.sessionKey, store.pins);
    try {
      const keys = Object.keys(localStorage).filter((k) => k.startsWith(PIN_PREFIX)).sort();
      while (keys.length > 12) localStorage.removeItem(keys.shift());
    } catch { /* storage unavailable */ }
    store.emit("pins");
  }

  store.playTs = (p) => tsMs(p.ts);

  return store;
}
