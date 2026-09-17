// Play cards: the stream (newest first, the default view) and one line under
// the beat that holds anchor_utterance_id in the transcript view. Tapping a
// card opens it in the drawer (js/drawer.js). Cards fade when stale; new
// ones are announced through a throttled aria-live region.

import { $, h, toast, tsMs } from "./dom.js";
import { MODE_KINDS, effectiveMode } from "./modes.js";

export const KIND_LABEL = {
  fact: "fact", check: "check", ask: "ask", point: "point", counter: "counter", steelman: "steelman",
  scaffold: "scaffold", remind: "remind", explain: "explain", catchup: "catch-up", answer: "answer",
};
export const SOURCE_LABEL = { notes: "notes", web: "web", wikipedia: "wikipedia", model: "model" };
export const VERDICT_LABEL = { supports: "Supports", contradicts: "Contradicts", unclear: "Unclear" };
const STALE_MS = 5 * 60 * 1000;
const VISIBLE_UNEXPANDED = 2;
const STREAM_COUNT = 40;
const ANNOUNCE_GAP_MS = 8000;

export function initPlays(ctx) {
  const { store, conv, transport } = ctx;
  const beatPlays = new Map(); // beat id → [play id] in arrival order
  const playBeat = new Map(); // play id → beat id
  const orphans = new Set(); // plays that arrived before any beat existed
  const views = new Map(); // play id → Set<view>
  const mainViews = new Map(); // play id → view inside the conversation
  const streamViews = new Map(); // play id → view inside the stream
  const moreBtns = new Map(); // beat id → "+N earlier" button
  const streamHost = $("stream-list");

  const isCard = (play) => !!play && !play.parent_id;

  // ── Placement ─────────────────────────────────────────────────────────────

  function attach(play) {
    const beat = store.beatOfUtterance(play.anchor_utterance_id) || store.beats[store.beats.length - 1];
    if (!beat) {
      orphans.add(play.id);
      return null;
    }
    orphans.delete(play.id);
    const prev = playBeat.get(play.id);
    if (prev === beat.id) return beat.id;
    if (prev) beatPlays.set(prev, (beatPlays.get(prev) || []).filter((id) => id !== play.id));
    playBeat.set(play.id, beat.id);
    if (!beatPlays.has(beat.id)) beatPlays.set(beat.id, []);
    beatPlays.get(beat.id).push(play.id);
    return beat.id;
  }

  function reconcile(container, desired) {
    let cur = container.firstChild;
    for (const node of desired) {
      if (node === cur) cur = cur.nextSibling;
      else container.insertBefore(node, cur);
    }
    while (cur) {
      const next = cur.nextSibling;
      cur.remove();
      cur = next;
    }
  }

  function renderBeat(beatId) {
    const p = conv.getParts(beatId);
    if (!p) return;
    const ids = (beatPlays.get(beatId) || []).filter((id) => store.plays.has(id) && !store.ui.dismissed.has(id));
    const showAll = store.ui.showAllBeats.has(beatId);
    const visible = new Array(ids.length).fill(false);
    let budget = VISIBLE_UNEXPANDED;
    for (let i = ids.length - 1; i >= 0; i--) {
      const id = ids[i];
      if (showAll || store.ui.revealed.has(id) || store.isPinned(id)) visible[i] = true;
      else if (budget > 0) { visible[i] = true; budget -= 1; }
    }
    const hidden = visible.filter((v) => !v).length;
    const desired = [];
    if (hidden) {
      let btn = moreBtns.get(beatId);
      if (!btn) {
        btn = h("button", { class: "play-more", type: "button" });
        btn.addEventListener("click", () => {
          store.ui.showAllBeats.add(beatId);
          renderBeat(beatId);
          p.plays.querySelector(".play-row")?.focus({ preventScroll: true });
        });
        moreBtns.set(beatId, btn);
      }
      btn.textContent = `+${hidden} earlier`;
      btn.setAttribute("aria-label", `Show ${hidden} earlier ${hidden === 1 ? "play" : "plays"} for this line`);
      desired.push(btn);
    }
    ids.forEach((id, i) => {
      if (!visible[i]) return;
      let v = mainViews.get(id);
      if (!v) {
        v = buildView(store.plays.get(id));
        mainViews.set(id, v);
      }
      desired.push(v.root);
    });
    reconcile(p.plays, desired);
  }

  function renderStream() {
    const ids = [];
    for (let i = store.playOrder.length - 1; i >= 0 && ids.length < STREAM_COUNT; i--) {
      const id = store.playOrder[i];
      if (isCard(store.plays.get(id)) && !store.ui.dismissed.has(id)) ids.push(id);
    }
    const keep = new Set(ids);
    for (const [id, v] of streamViews) {
      if (keep.has(id)) continue;
      views.get(id)?.delete(v);
      streamViews.delete(id);
    }
    const desired = ids.map((id) => {
      if (!streamViews.has(id)) streamViews.set(id, buildView(store.plays.get(id)));
      return streamViews.get(id).root;
    });
    reconcile(streamHost, desired);
    $("stream-empty").hidden = ids.length > 0;
  }

  function emphasized(play) {
    if (play.origin === "tap") return true;
    const kinds = MODE_KINDS[effectiveMode(store).mode] || [];
    return kinds.includes(play.kind);
  }

  // ── Card view ─────────────────────────────────────────────────────────────

  function sourceTag(play) {
    // "model" is the default; only a real source is worth a label.
    return play.source && play.source !== "model" ? SOURCE_LABEL[play.source] || play.source : "";
  }

  function buildView(play) {
    const root = h("div", { class: "play", dataset: { playId: play.id, kind: play.kind || "" } });
    const row = h("button", { class: "play-row", type: "button", "aria-haspopup": "dialog" });
    const kind = h("span", { class: "play-kind" });
    const title = h("span", { class: "play-title" });
    const src = h("span", { class: "play-src" });
    const thread = h("span", { class: "play-thread", hidden: true });
    row.append(kind, title, thread, src);
    root.append(row);
    const view = { root, row, kind, title, src, thread, playId: play.id };
    row.addEventListener("click", () => ctx.drawer.open(play.id, { from: row }));
    if (!views.has(play.id)) views.set(play.id, new Set());
    views.get(play.id).add(view);
    sync(view);
    return view;
  }

  function isStale(play, pinned) {
    if (play.origin === "tap" || pinned || ctx.drawer?.isOpen(play.id)) return false;
    const t = tsMs(play.ts);
    return !Number.isNaN(t) && transport.now() - t > STALE_MS;
  }

  function sync(view) {
    const play = store.plays.get(view.playId);
    if (!play) return;
    const pinned = store.isPinned(play.id);
    const active = !!ctx.drawer?.isOpen(play.id);
    const answers = store.childrenOf(play.id).length;
    view.kind.textContent = KIND_LABEL[play.kind] || play.kind || "play";
    view.kind.classList.toggle("emph", emphasized(play));
    view.title.textContent = play.title || "";
    view.src.textContent = sourceTag(play);
    view.thread.hidden = answers === 0;
    view.thread.textContent = answers ? `${answers} ${answers === 1 ? "answer" : "answers"}` : "";
    view.root.classList.toggle("tap", play.origin === "tap");
    view.root.classList.toggle("pinned", pinned);
    view.root.classList.toggle("active", active);
    view.root.classList.toggle("stale", isStale(play, pinned));
    view.row.setAttribute("aria-expanded", String(active));
    view.row.setAttribute("aria-label", `${KIND_LABEL[play.kind] || "play"}: ${play.title || ""}${pinned ? " (pinned)" : ""}. Open`);
  }

  function syncPlay(id) {
    for (const v of views.get(id) || []) sync(v);
  }

  // ── Dismiss (from the drawer) ─────────────────────────────────────────────

  function dismiss(id) {
    const beatId = playBeat.get(id);
    store.ui.dismissed.add(id);
    if (beatId) renderBeat(beatId);
    renderStream();
    toast("Play dismissed", {
      timeout: 8000,
      actionLabel: "Undo",
      onAction: () => {
        store.ui.dismissed.delete(id);
        if (beatId) renderBeat(beatId);
        renderStream();
      },
    });
  }

  // ── Announcements (aria-live, throttled) ──────────────────────────────────

  let queue = [];
  let timer = null;
  let lastAt = 0;
  function announce(play) {
    queue.push(play);
    if (timer) return;
    timer = setTimeout(() => {
      timer = null;
      lastAt = Date.now();
      const q = queue;
      queue = [];
      const last = q[q.length - 1];
      const region = $("live-region");
      if (region && last) {
        region.textContent = q.length === 1
          ? `New ${KIND_LABEL[last.kind] || "play"}: ${last.title}`
          : `${q.length} new plays. Latest: ${last.title}`;
      }
    }, Math.max(400, lastAt + ANNOUNCE_GAP_MS - Date.now()));
  }

  // ── Store wiring ──────────────────────────────────────────────────────────

  store.on("reset", () => {
    beatPlays.clear();
    playBeat.clear();
    orphans.clear();
    views.clear();
    mainViews.clear();
    streamViews.clear();
    moreBtns.clear();
    for (const id of store.playOrder) {
      const play = store.plays.get(id);
      if (isCard(play)) attach(play);
    }
    for (const beatId of beatPlays.keys()) renderBeat(beatId);
    streamHost.replaceChildren();
    renderStream();
  });

  store.on("play", ({ play, isNew }) => {
    if (!isCard(play)) {
      if (play.parent_id) syncPlay(play.parent_id);
      if (isNew) announce(play);
      return;
    }
    const stick = conv.shouldStick();
    if (isNew) store.sealBeatOf(play.anchor_utterance_id);
    const prev = playBeat.get(play.id);
    const beatId = attach(play);
    syncPlay(play.id);
    if (prev && prev !== beatId) renderBeat(prev);
    if (beatId) renderBeat(beatId);
    renderStream();
    if (!isNew) return;
    announce(play);
    if (!ctx.isTranscript()) {
      if (play.origin === "tap") $("scroller").scrollTo({ top: 0, behavior: "smooth" });
      return;
    }
    if (stick) conv.scrollToBottom();
    else if (play.origin === "tap") mainViews.get(play.id)?.root.scrollIntoView({ block: "nearest", behavior: "smooth" });
  });

  const resyncAll = () => {
    for (const id of views.keys()) syncPlay(id);
  };
  store.on("topic", resyncAll);
  store.on("goal", resyncAll);
  store.on("pins", resyncAll);

  store.on("utterance", () => {
    if (!orphans.size) return;
    for (const id of [...orphans]) {
      const beatId = store.plays.has(id) ? attach(store.plays.get(id)) : null;
      if (beatId) renderBeat(beatId);
    }
  });

  store.on("split", ({ from, to }) => {
    const moved = new Set(to.uttIds);
    for (const id of [...(beatPlays.get(from.id) || [])]) {
      const play = store.plays.get(id);
      if (play && moved.has(play.anchor_utterance_id)) attach(play);
    }
    renderBeat(from.id);
    renderBeat(to.id);
  });

  setInterval(() => {
    for (const set of views.values()) for (const v of set) {
      const play = store.plays.get(v.playId);
      if (play) v.root.classList.toggle("stale", isStale(play, store.isPinned(play.id)));
    }
  }, 15000);

  return {
    renderStream,
    syncPlay,
    dismiss,
    // The card's element in the transcript view, if it is rendered there.
    elementOf: (id) => mainViews.get(id)?.root || null,
  };
}
