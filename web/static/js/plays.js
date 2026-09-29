// Plays as callouts under the beat that holds anchor_utterance_id
// (logic/callouts.js decides the look). Short facts become dotted terms in
// the line; at most one "say it" card is open; every callout opens its
// detail (sources, follow-ups, ask box) in place. New plays are announced
// through a throttled aria-live region.

import { $, h, toast, tsMs } from "./dom.js";
import { calloutLook, findTerm, pickExpanded, shouldAutoFold, nextCard } from "./logic/callouts.js";
import { buildCallout } from "./callouts.js";

export const KIND_LABEL = {
  fact: "fact", check: "check", ask: "ask", point: "point", counter: "counter", steelman: "steelman",
  scaffold: "scaffold", remind: "remind", explain: "explain", catchup: "catch-up", answer: "answer",
};
export const SOURCE_LABEL = { notes: "notes", web: "web", wikipedia: "wikipedia", model: "model" };
export const VERDICT_LABEL = { supports: "Supports", contradicts: "Contradicts", unclear: "Unclear" };
const STALE_MS = 5 * 60 * 1000;
const VISIBLE_UNEXPANDED = 2;
const ANNOUNCE_GAP_MS = 8000;
const CARD_LOOKS = new Set(["suggest", "angle"]);

export function initPlays(ctx) {
  const { store, conv, transport } = ctx;
  const beatPlays = new Map(); // beat id → [play id] in arrival order
  const playBeat = new Map(); // play id → beat id
  const orphans = new Set(); // plays that arrived before any beat existed
  const mainViews = new Map(); // play id → callout view inside the conversation
  const termButtons = new Map(); // play id → the dotted term button in the line
  const moreBtns = new Map(); // beat id → "+N earlier" button
  let expandedCard = null;
  let userOpened = false; // the open card was opened by a tap, not auto-picked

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

  // ── Cards: one open at a time ─────────────────────────────────────────────

  function cardList() {
    return store.playOrder.map((id) => store.plays.get(id))
      .filter((p) => p && CARD_LOOKS.has(calloutLook(p)))
      .map((p) => ({ id: p.id, ts: tsMs(p.ts), look: calloutLook(p), dismissed: store.ui.dismissed.has(p.id) }));
  }

  // Folding and unfolding changes heights inside the scroller, so it goes
  // through the writer to keep the reader's line still.
  function setExpanded(id, { byUser = false } = {}) {
    conv.mutate(() => {
      expandedCard = id;
      userOpened = byUser && id != null;
      for (const [pid, v] of mainViews) if (CARD_LOOKS.has(v.look)) v.setExpanded(pid === id);
    });
  }

  function autoExpand() {
    setExpanded(pickExpanded(cardList(), transport.now(), STALE_MS));
  }

  function toggleCard(id) {
    setExpanded(expandedCard === id ? null : id, { byUser: true });
  }

  function anotherCard(id) {
    const next = nextCard(cardList(), id);
    if (!next) {
      toast("No other suggestions yet", { timeout: 2500 });
      return;
    }
    setExpanded(next, { byUser: true });
    const el = mainViews.get(next)?.root;
    if (el) conv.flash(el);
  }

  function viewFor(play) {
    let v = mainViews.get(play.id);
    if (!v) {
      v = buildCallout(play, calloutLook(play), ctx, { expanded: play.id === expandedCard, onToggle: toggleCard, onAnother: anotherCard });
      mainViews.set(play.id, v);
    }
    return v;
  }

  // ── Terms: a short fact becomes a dotted word in the line ─────────────────

  function placeTerm(play) {
    if (termButtons.get(play.id)?.isConnected) return true;
    const span = document.querySelector(`.utt[data-uid="${CSS.escape(play.anchor_utterance_id || "")}"]`);
    if (!span) return false;
    for (const node of [...span.childNodes]) {
      if (node.nodeType !== Node.TEXT_NODE) continue;
      const r = findTerm(node.data, play.quote);
      if (!r) continue;
      const hit = node.splitText(r.start);
      hit.splitText(r.end - r.start);
      const btn = h("button", { class: "term", type: "button", "aria-expanded": String(store.ui.revealed.has(play.id)), text: hit.data });
      hit.replaceWith(btn);
      btn.addEventListener("click", () => {
        const open = !store.ui.revealed.has(play.id);
        if (open) store.ui.revealed.add(play.id); else store.ui.revealed.delete(play.id);
        btn.setAttribute("aria-expanded", String(open));
        const beatId = playBeat.get(play.id);
        conv.mutate(() => { if (beatId) renderBeat(beatId); });
      });
      termButtons.set(play.id, btn);
      return true;
    }
    return false;
  }

  // ── One beat's callouts ───────────────────────────────────────────────────

  function renderBeat(beatId) {
    const p = conv.getParts(beatId);
    if (!p) return;
    const ids = [];
    for (const id of beatPlays.get(beatId) || []) {
      const play = store.plays.get(id);
      if (!play || store.ui.dismissed.has(id)) continue;
      const look = calloutLook(play);
      if (look === "thread") continue;
      if (look === "term" && placeTerm(play)) {
        if (store.ui.revealed.has(id)) ids.push(id);
        continue;
      }
      if (look === "term" && !mainViews.has(id)) mainViews.set(id, buildCallout(play, "quiet", ctx, {}));
      ids.push(id);
    }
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
          conv.mutate(() => renderBeat(beatId));
          p.plays.querySelector(".callout-focus")?.focus({ preventScroll: true });
        });
        moreBtns.set(beatId, btn);
      }
      btn.textContent = `+${hidden} earlier`;
      btn.setAttribute("aria-label", `Show ${hidden} earlier ${hidden === 1 ? "note" : "notes"} for this line`);
      desired.push(btn);
    }
    ids.forEach((id, i) => {
      if (visible[i]) desired.push(viewFor(store.plays.get(id)).root);
    });
    reconcile(p.plays, desired);
  }

  function isStale(play) {
    if (!play || play.origin === "tap" || store.isPinned(play.id) || mainViews.get(play.id)?.isDetailOpen()) return false;
    const t = tsMs(play.ts);
    return !Number.isNaN(t) && transport.now() - t > STALE_MS;
  }

  // Scroll to a play's callout, open it and flash it (the pinned tray).
  function reveal(id) {
    const play = store.plays.get(id);
    if (!play) return false;
    const beatId = playBeat.get(id);
    if (beatId) {
      store.ui.showAllBeats.add(beatId);
      if (calloutLook(play) === "term") store.ui.revealed.add(id);
      conv.mutate(() => renderBeat(beatId));
    }
    const v = mainViews.get(id);
    if (!v) return false;
    if (CARD_LOOKS.has(v.look)) setExpanded(id, { byUser: true });
    v.openDetail?.();
    v.root.scrollIntoView({ block: "center", behavior: "smooth" });
    requestAnimationFrame(() => conv.flash(v.root));
    return true;
  }

  // Esc: close whichever detail is open. True when something closed.
  function closeOpen() {
    let closed = false;
    for (const v of mainViews.values()) {
      if (v.isDetailOpen?.()) {
        v.closeDetail();
        closed = true;
      }
    }
    return closed;
  }

  // ── Dismiss ───────────────────────────────────────────────────────────────

  function dismiss(id) {
    const beatId = playBeat.get(id);
    store.ui.dismissed.add(id);
    if (expandedCard === id) autoExpand();
    if (beatId) conv.mutate(() => renderBeat(beatId));
    toast("Dismissed", {
      timeout: 8000,
      actionLabel: "Undo",
      onAction: () => {
        store.ui.dismissed.delete(id);
        if (beatId) conv.mutate(() => renderBeat(beatId));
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
          ? `New note: ${store.resolveText(last.title)}`
          : `${q.length} new notes. Latest: ${store.resolveText(last.title)}`;
      }
    }, Math.max(400, lastAt + ANNOUNCE_GAP_MS - Date.now()));
  }

  // ── Store wiring ──────────────────────────────────────────────────────────

  store.on("reset", () => {
    beatPlays.clear();
    playBeat.clear();
    orphans.clear();
    mainViews.clear();
    termButtons.clear();
    moreBtns.clear();
    expandedCard = pickExpanded(cardList(), transport.now(), STALE_MS);
    userOpened = false;
    for (const id of store.playOrder) {
      const play = store.plays.get(id);
      if (isCard(play)) attach(play);
    }
    for (const beatId of beatPlays.keys()) renderBeat(beatId);
  });

  store.on("speaker", () => {
    // Names in labels and quotes: rebuild views lazily on next render.
    for (const [id, v] of mainViews) {
      if (v.look === "quiet" || v.look === "away") continue;
      const beatId = playBeat.get(id);
      mainViews.delete(id);
      if (beatId) conv.schedule(() => renderBeat(beatId));
    }
  });

  store.on("play", ({ play, isNew }) => {
    if (!isCard(play)) {
      // An answer: thread it under its card, in place.
      mainViews.get(play.parent_id)?.refresh?.();
      if (isNew) announce(play);
      return;
    }
    // Seal now, not at the next frame: a line that arrives before then must
    // start below the card, or the card sits where new speech lands.
    if (isNew) store.sealBeatOf(play.anchor_utterance_id);
    conv.schedule(() => {
      const prev = playBeat.get(play.id);
      const beatId = attach(play);
      if (!isNew) mainViews.delete(play.id);
      if (prev && prev !== beatId) renderBeat(prev);
      if (beatId) renderBeat(beatId);
      if (!isNew) return;
      if (CARD_LOOKS.has(calloutLook(play)) && !userOpened) autoExpand();
      announce(play);
      if (play.origin === "tap" && !conv.isAtBottom()) mainViews.get(play.id)?.root.scrollIntoView({ block: "nearest", behavior: "smooth" });
    });
  });

  store.on("utterance", () => {
    if (!orphans.size) return;
    conv.schedule(() => {
      for (const id of [...orphans]) {
        const beatId = store.plays.has(id) ? attach(store.plays.get(id)) : null;
        if (beatId) renderBeat(beatId);
      }
    });
  });

  // Runs after beats.js rebuilt the split beats (same queue, later slot).
  store.on("split", ({ from, to }) => conv.schedule(() => {
    const moved = new Set(to.uttIds);
    for (const id of [...(beatPlays.get(from.id) || [])]) {
      const play = store.plays.get(id);
      if (!play || !moved.has(play.anchor_utterance_id)) continue;
      termButtons.delete(id);
      attach(play);
    }
    renderBeat(from.id);
    renderBeat(to.id);
  }));

  store.on("act", (a) => {
    for (const v of mainViews.values()) v.onAct?.(a);
  });
  store.on("pins", () => {
    for (const v of mainViews.values()) v.refreshVotes?.();
  });

  setInterval(() => {
    if (shouldAutoFold({ id: expandedCard, stale: isStale(store.plays.get(expandedCard)), userOpened })) setExpanded(null);
  }, 15000);

  return {
    dismiss,
    reveal,
    closeOpen,
    // The callout (or term) for a play in the conversation, if rendered.
    elementOf: (id) => mainViews.get(id)?.root || termButtons.get(id) || null,
  };
}
