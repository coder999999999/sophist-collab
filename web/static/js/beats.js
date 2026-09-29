// Conversation spine: beats (one speaker turn), topic dividers, scrolling.
// Incremental DOM only; a full render happens on reset (reconnect).

import { $, h, fmtClock } from "./dom.js";
import { isBackchannel, SETTLE_AFTER } from "./logic/transcript.js";

const BOTTOM_SLOP = 80;

export function initConversation(ctx) {
  const { store } = ctx;
  const scroller = $("scroller");
  const spine = $("spine");
  const parts = new Map(); // beat id → { el, head, name, sr, time, text, plays, work }
  const dividers = new Map(); // anchor utterance id → element
  const beatEls = [];
  const bottomListeners = [];
  let atBottom = true;
  let scrollQueued = false;
  // Leaving the live edge requires user intent (wheel, touch, keys, scrollbar
  // drag). Layout-driven scroll events (content-visibility settling heights,
  // scroll anchoring, fonts) must never unpin the view.
  let intentUntil = 0;
  const intent = (ms) => () => { intentUntil = Math.max(intentUntil, performance.now() + ms); };
  scroller.addEventListener("wheel", intent(500), { passive: true });
  scroller.addEventListener("touchmove", intent(1500), { passive: true });
  scroller.addEventListener("touchend", intent(1500), { passive: true });
  scroller.addEventListener("keydown", intent(800));
  scroller.addEventListener("pointerdown", () => { intentUntil = Infinity; });
  window.addEventListener("pointerup", () => { if (intentUntil === Infinity) intentUntil = performance.now() + 500; });

  function setAtBottom(value) {
    if (value === atBottom) return;
    atBottom = value;
    for (const fn of bottomListeners) fn(atBottom);
  }

  scroller.addEventListener("scroll", () => {
    const gap = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight;
    if (gap < BOTTOM_SLOP) setAtBottom(true);
    // Big jumps (find-in-page, assistive tech) count as leaving too.
    else if (performance.now() < intentUntil || gap > scroller.clientHeight) setAtBottom(false);
  }, { passive: true });

  function scrollToBottom({ smooth = false } = {}) {
    if (smooth) {
      scroller.scrollTo({ top: scroller.scrollHeight, behavior: "smooth" });
      setTimeout(() => scrollToBottom(), 450);
      return;
    }
    if (scrollQueued) return;
    scrollQueued = true;
    let lastHeight = -1;
    let frames = 0;
    // Re-pin until heights stop changing (content-visibility settles lazily).
    const step = () => {
      if (!atBottom) { // the user moved away before/while settling: stop pinning
        scrollQueued = false;
        return;
      }
      scroller.scrollTop = scroller.scrollHeight;
      frames += 1;
      if (frames < 10 && scroller.scrollHeight !== lastHeight) {
        lastHeight = scroller.scrollHeight;
        requestAnimationFrame(step);
        return;
      }
      scrollQueued = false;
      setAtBottom(true);
    };
    requestAnimationFrame(step);
  }

  function uttSpan(u) {
    return h("span", { class: "utt", dataset: { uid: u.id }, title: fmtClock(u.timestamp, true), text: u.text });
  }

  function appendUtt(p, u) {
    if (!u) return;
    if (p.text.childNodes.length) p.text.append(" ");
    p.text.append(uttSpan(u));
  }

  function markBackchannel(beat, p) {
    const only = beat.uttIds.length === 1 ? store.uttById.get(beat.uttIds[0]) : null;
    p.el.classList.toggle("bc", !!only && isBackchannel(only.text));
  }

  function buildBeat(beat) {
    const first = store.uttById.get(beat.uttIds[0]);
    const name = store.speakerName(first);
    const el = h("article", { class: beat.isUser ? "beat user" : "beat", dataset: { beatId: beat.id, spk: beat.speaker } });
    el.style.setProperty("--spk", store.speakerColor(beat.label, beat.isUser));
    const nameEl = h("span", { class: "name", text: name });
    const time = h("time", { class: "beat-time", datetime: first?.timestamp || "", text: fmtClock(first?.timestamp) });
    const who = h("div", { class: "beat-who", "aria-hidden": "true" }, nameEl, time, h("span", { class: "beat-status", text: "talking" }));
    const sr = h("span", { class: "sr-only", text: `${name}: ` });
    const text = h("p", { class: "beat-text", tabindex: "0", "aria-describedby": "beat-hint" });
    const plays = h("div", { class: "beat-plays" });
    const work = h("div", { class: "beat-work" });
    el.append(who, h("div", { class: "beat-body" }, sr, text, plays, work));
    const p = { el, head: who, name: nameEl, sr, time, text, plays, work };
    parts.set(beat.id, p);
    for (const id of beat.uttIds) appendUtt(p, store.uttById.get(id));
    markBackchannel(beat, p);
    return p;
  }

  function trackBeat(el) {
    beatEls.push(el);
    if (beatEls.length > SETTLE_AFTER) beatEls[beatEls.length - 1 - SETTLE_AFTER].classList.add("settled");
  }

  function buildSep(text, extra = {}) {
    return h("div", { class: "sep", role: "separator", ...extra }, h("span", { class: "sep-text", text }));
  }

  function buildDivider(t) {
    return buildSep(`${t.topic} · ${fmtClock(t.ts)}`, { "aria-label": `New topic: ${t.topic}`, dataset: { anchor: t.anchor_utterance_id } });
  }

  function buildJoined(j) {
    return buildSep(`You joined at ${fmtClock(j.ts)}`, { dataset: { joined: "1" } });
  }

  function refreshHead(beatId) {
    const p = parts.get(beatId);
    const beat = store.beatById.get(beatId);
    if (!p || !beat) return;
    const prev = p.el.previousElementSibling;
    p.el.classList.toggle("cont", !!prev && prev.classList.contains("beat") && prev.dataset.spk === beat.speaker);
  }

  function renderAll() {
    parts.clear();
    dividers.clear();
    beatEls.length = 0;
    const frag = document.createDocumentFragment();
    let prevKey = null;
    const joined = store.joinedAfter;
    for (const beat of store.beats) {
      const p = buildBeat(beat);
      const brk = store.breaks.get(beat.uttIds[0]);
      if (brk) {
        const d = buildDivider(brk);
        dividers.set(beat.uttIds[0], d);
        frag.append(d);
        prevKey = null;
      }
      p.el.classList.toggle("cont", prevKey === beat.speaker);
      prevKey = beat.speaker;
      frag.append(p.el);
      beatEls.push(p.el);
      if (joined && beat.uttIds.includes(joined.uttId)) {
        frag.append(buildJoined(joined));
        prevKey = null;
      }
    }
    for (const el of beatEls.slice(0, -SETTLE_AFTER)) el.classList.add("settled");
    spine.replaceChildren(frag);
    setAtBottom(true);
    scrollToBottom();
  }

  function placeDivider(anchorId) {
    if (dividers.has(anchorId)) return;
    const t = store.breaks.get(anchorId);
    const beat = store.beatOfUtterance(anchorId);
    const p = beat && parts.get(beat.id);
    if (!t || !p) return;
    const d = buildDivider(t);
    spine.insertBefore(d, p.el);
    dividers.set(anchorId, d);
    refreshHead(beat.id);
  }

  store.on("reset", renderAll);

  // Follow the live edge only when already at the bottom, and not while the
  // user is working on a selected line (the action bar would scroll away).
  function shouldStick() {
    return atBottom && !ctx.actions?.hasSelection();
  }

  store.on("utterance", ({ utt, beat, isNewBeat }) => {
    const stick = shouldStick();
    if (isNewBeat) {
      const p = buildBeat(beat);
      if (store.breaks.has(utt.id)) {
        const d = buildDivider(store.breaks.get(utt.id));
        dividers.set(utt.id, d);
        spine.append(d);
      }
      spine.append(p.el);
      trackBeat(p.el);
      refreshHead(beat.id);
    } else {
      appendUtt(parts.get(beat.id), utt);
      markBackchannel(beat, parts.get(beat.id));
    }
    if (stick) scrollToBottom();
  });

  store.on("split", ({ from, to }) => {
    const src = parts.get(from.id);
    if (!src) return;
    const moved = new Set(to.uttIds);
    for (const span of [...src.text.querySelectorAll(".utt")]) {
      if (!moved.has(span.dataset.uid)) continue;
      const prev = span.previousSibling;
      if (prev && prev.nodeType === Node.TEXT_NODE) prev.remove();
      span.remove();
    }
    const p = buildBeat(to);
    src.el.after(p.el);
    trackBeat(p.el);
    markBackchannel(from, src);
    refreshHead(to.id);
  });

  store.on("topic", (t) => {
    if (t.beat_break && t.anchor_utterance_id) {
      const stick = shouldStick();
      placeDivider(t.anchor_utterance_id);
      if (stick) scrollToBottom();
    }
  });

  store.on("speaker", () => {
    for (const [beatId, p] of parts) {
      const beat = store.beatById.get(beatId);
      if (!beat) continue;
      const name = store.speakerName(store.uttById.get(beat.uttIds[0]));
      p.name.textContent = name;
      p.sr.textContent = `${name}: `;
      p.el.dataset.spk = beat.speaker;
    }
  });

  return {
    getParts: (beatId) => parts.get(beatId),
    isAtBottom: () => atBottom,
    shouldStick,
    onBottomChange: (fn) => bottomListeners.push(fn),
    scrollToBottom,
    // Keep the view pinned to the bottom across a layout change we cause.
    keepBottom(fn) {
      const stick = atBottom;
      fn();
      if (stick) scrollToBottom();
    },
    jumpToLive() {
      scrollToBottom({ smooth: true });
    },
    flash(el) {
      if (!el) return;
      intentUntil = performance.now() + 1500; // a deliberate jump away from live
      el.scrollIntoView({ block: "center", behavior: "smooth" });
      el.classList.remove("flash");
      void el.offsetWidth;
      el.classList.add("flash");
    },
  };
}
