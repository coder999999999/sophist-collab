// Play cards: the stream (newest first, the default view) and one line under
// the beat that holds anchor_utterance_id in the transcript view. Expand in
// place, feedback actions, fade when stale, throttled aria-live announcement.

import { $, h, icon, fmtMs, fmtUsdPrecise, shortModel, isUrl, shortDomain, shortPath, copyText, toast, tsMs } from "./dom.js";
import { MODE_KINDS, effectiveMode } from "./modes.js";

export const KIND_LABEL = {
  fact: "fact", check: "check", ask: "ask", point: "point", counter: "counter", steelman: "steelman",
  scaffold: "scaffold", remind: "remind", explain: "explain", catchup: "catch-up",
};
const SOURCE_LABEL = { notes: "notes", web: "web", wikipedia: "wikipedia", model: "model" };
const VERDICT_LABEL = { supports: "Supports", contradicts: "Contradicts", unclear: "Unclear" };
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
  let viewSeq = 0;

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
      if (showAll || store.ui.expanded.has(id) || store.ui.revealed.has(id) || store.isPinned(id)) visible[i] = true;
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
          const firstChip = p.plays.querySelector(".play-row");
          firstChip?.focus({ preventScroll: true });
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
      if (store.plays.has(id) && !store.ui.dismissed.has(id)) ids.push(id);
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

  // ── Chip view ─────────────────────────────────────────────────────────────

  function sourceTag(play) {
    const src = SOURCE_LABEL[play.source] || play.source || "";
    return play.origin === "tap" ? (src ? `you asked · ${src}` : "you asked") : src;
  }

  function metaLine(play) {
    const bits = [];
    if (play.lane) bits.push(`${play.lane} lane`);
    if (play.model) bits.push(shortModel(play.model));
    if (play.latency_ms != null) bits.push(fmtMs(play.latency_ms));
    if (play.cost_usd != null) bits.push(fmtUsdPrecise(play.cost_usd));
    return bits.join(" · ");
  }

  function buildView(play) {
    viewSeq += 1;
    const bodyId = `play-body-${viewSeq}`;
    const root = h("div", { class: "play", dataset: { playId: play.id, kind: play.kind || "" } });
    const row = h("button", { class: "play-row", type: "button", "aria-expanded": "false", "aria-controls": bodyId });
    const kind = h("span", { class: "play-kind" });
    const title = h("span", { class: "play-title" });
    const src = h("span", { class: "play-src" });
    row.append(kind, title, src);
    const body = h("div", { class: "play-body", id: bodyId, hidden: true });
    root.append(row, body);
    const view = { root, row, kind, title, src, body, built: false, playId: play.id, buttons: null };
    row.addEventListener("click", () => toggleExpanded(play.id));
    if (!views.has(play.id)) views.set(play.id, new Set());
    views.get(play.id).add(view);
    sync(view);
    return view;
  }

  function fillBody(view, play) {
    const nodes = [];
    if (play.kind === "check" && play.verdict && VERDICT_LABEL[play.verdict]) {
      nodes.push(h("span", { class: `verdict verdict-${play.verdict}` }, VERDICT_LABEL[play.verdict]));
    }
    if (play.body) {
      const lines = String(play.body).split("\n").map((l) => l.trim()).filter(Boolean);
      const numbered = lines.length > 1 && lines.every((l) => /^\d+[.)]\s/.test(l));
      if (numbered) nodes.push(h("ol", { class: "play-lines" }, lines.map((l) => h("li", { text: l.replace(/^\d+[.)]\s*/, "") }))));
      else if (lines.length > 1) nodes.push(h("ul", { class: "play-lines" }, lines.map((l) => h("li", { text: l.replace(/^[-•]\s*/, "") }))));
      else nodes.push(h("p", { class: "play-text", text: lines[0] || "" }));
    }
    if (play.quote) nodes.push(h("p", { class: "play-quote" }, h("span", { class: "play-quote-label", text: "from " }), h("q", { text: play.quote })));
    const foot = h("div", { class: "play-foot" });
    if (play.url) {
      if (isUrl(play.url)) {
        foot.append(h("a", { class: "play-link", href: play.url, target: "_blank", rel: "noopener noreferrer" },
          shortDomain(play.url), icon("external", 12), h("span", { class: "sr-only", text: " (opens in a new tab)" })));
      } else {
        const btn = h("button", { class: "play-link", type: "button", title: play.url }, icon("copy", 12), shortPath(play.url));
        btn.addEventListener("click", async () => {
          const ok = await copyText(play.url);
          toast(ok ? `Path copied: ${play.url}` : `Couldn't copy. Path: ${play.url}`, { kind: ok ? "info" : "error", timeout: ok ? 3000 : 8000 });
        });
        foot.append(btn);
      }
    }
    const meta = metaLine(play);
    if (meta) foot.append(h("span", { class: "play-meta", text: meta }));
    nodes.push(foot);

    const mk = (act, label, glyph) => {
      const b = h("button", { class: "ghost", type: "button", dataset: { act } }, glyph ? icon(glyph, 14) : null, h("span", { text: label }));
      b.addEventListener("click", () => onAction(play.id, act, view));
      return b;
    };
    const buttons = {
      pin: mk("pin", "Pin", "star"),
      up: mk("up", "Useful"),
      down: mk("down", "Not useful"),
      dismiss: mk("dismiss", "Dismiss", "x"),
    };
    nodes.push(h("div", { class: "play-actions" }, buttons.pin, buttons.up, buttons.down, buttons.dismiss));
    view.body.replaceChildren(...nodes);
    view.buttons = buttons;
    view.built = true;
  }

  function isStale(play, open, pinned) {
    if (play.origin === "tap" || open || pinned) return false;
    const t = tsMs(play.ts);
    return !Number.isNaN(t) && transport.now() - t > STALE_MS;
  }

  function sync(view) {
    const play = store.plays.get(view.playId);
    if (!play) return;
    const open = store.ui.expanded.has(play.id);
    const pinned = store.isPinned(play.id);
    view.kind.textContent = KIND_LABEL[play.kind] || play.kind || "play";
    view.kind.classList.toggle("emph", emphasized(play));
    view.title.textContent = play.title || "";
    view.src.textContent = sourceTag(play);
    view.root.classList.toggle("open", open);
    view.root.classList.toggle("tap", play.origin === "tap");
    view.root.classList.toggle("pinned", pinned);
    view.root.classList.toggle("stale", isStale(play, open, pinned));
    view.row.setAttribute("aria-expanded", String(open));
    if (open && !view.built) fillBody(view, play);
    view.body.hidden = !open;
    if (view.buttons) {
      const vote = store.ui.votes.get(play.id);
      view.buttons.pin.setAttribute("aria-pressed", String(pinned));
      view.buttons.pin.lastChild.textContent = pinned ? "Pinned" : "Pin";
      view.buttons.up.setAttribute("aria-pressed", String(vote === "up"));
      view.buttons.down.setAttribute("aria-pressed", String(vote === "down"));
    }
  }

  function syncPlay(id) {
    for (const v of views.get(id) || []) sync(v);
  }

  // ── Interactions ──────────────────────────────────────────────────────────

  function toggleExpanded(id) {
    const beatId = playBeat.get(id);
    conv.keepBottom(() => {
      if (store.ui.expanded.has(id)) {
        store.ui.expanded.delete(id);
        store.ui.revealed.add(id); // don't vanish into "+N" right after collapsing
      } else {
        store.ui.expanded.add(id);
      }
      syncPlay(id);
      if (beatId) renderBeat(beatId);
    });
  }

  function vote(id, v) {
    transport.send("POST", "/api/collab/feedback", { play_id: id, vote: v }).catch(() => {
      /* Feedback is best-effort; an older backend without the endpoint is fine. */
    });
  }

  function onAction(id, act, view) {
    const play = store.plays.get(id);
    if (!play) return;
    if (act === "pin") {
      if (store.isPinned(id)) {
        store.unpin(id);
      } else {
        const anchor = store.uttById.get(play.anchor_utterance_id);
        store.pin({
          id, type: "play", kind: play.kind, title: play.title, body: play.body, quote: play.quote,
          url: play.url, source: play.source, speaker: anchor ? store.speakerName(anchor) : "", ts: play.ts,
          anchor_utterance_id: play.anchor_utterance_id,
        });
        vote(id, "pin");
      }
      return;
    }
    if (act === "up" || act === "down") {
      if (store.ui.votes.get(id) === act) store.ui.votes.delete(id);
      else {
        store.ui.votes.set(id, act);
        vote(id, act);
      }
      syncPlay(id);
      return;
    }
    if (act === "dismiss") {
      const hadFocus = view.root.contains(document.activeElement);
      const beatId = playBeat.get(id);
      store.ui.dismissed.add(id);
      store.ui.expanded.delete(id);
      if (beatId) renderBeat(beatId);
      renderStream();
      vote(id, "dismiss");
      if (hadFocus) {
        const p = beatId && conv.getParts(beatId);
        (p?.plays.querySelector(".play-row") || p?.text)?.focus({ preventScroll: true });
      }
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
    for (const id of store.playOrder) attach(store.plays.get(id));
    for (const beatId of beatPlays.keys()) renderBeat(beatId);
    streamHost.replaceChildren();
    renderStream();
  });

  store.on("play", ({ play, isNew }) => {
    const stick = conv.shouldStick();
    if (isNew && play.origin === "tap") store.ui.expanded.add(play.id);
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

  store.on("pins", () => {
    for (const id of views.keys()) syncPlay(id);
  });

  setInterval(() => {
    for (const set of views.values()) for (const v of set) {
      const play = store.plays.get(v.playId);
      if (play) v.root.classList.toggle("stale", isStale(play, store.ui.expanded.has(play.id), store.isPinned(play.id)));
    }
  }, 15000);

  return {
    renderStream,
    // Make a play visible + expanded in the conversation; returns its element.
    reveal(id) {
      const beatId = playBeat.get(id);
      if (!beatId || !store.plays.has(id)) return null;
      store.ui.dismissed.delete(id);
      store.ui.expanded.add(id);
      renderBeat(beatId);
      syncPlay(id);
      return mainViews.get(id)?.root || null;
    },
  };
}
