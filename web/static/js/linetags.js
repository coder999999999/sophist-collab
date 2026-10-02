// Line tags on the transcript (spec 2026-10-02-line-tags-design.md).
//
// Self-contained: beats.js doesn't know tags exist. Each tag is a small
// word placed right after its line's `.utt[data-uid]` span, and paint()
// puts every tag back where it belongs after the transcript re-renders,
// splits a turn, or the level changes. Without this module (or with the
// feature switched off on the server) the transcript is untouched.

import { $, h } from "./dom.js";
import { applyEvent, emptyState, fromSnapshot, isFunTag, normalizeLevel, tagTip, visibleTags } from "./logic/linetags.js";

export function initLineTags(ctx) {
  const { store, transport } = ctx;
  const spine = $("spine");
  let state = emptyState();
  // Ids whose tag just arrived live: those fade in; repaints don't.
  const fresh = new Set();
  let raf = 0;

  async function load() {
    const snap = await transport.get("/api/collab/line_tags");
    state = fromSnapshot(snap);
    fresh.clear();
    store.emit("line_tags_state", state);
    schedule();
  }

  function schedule() {
    if (!raf) raf = requestAnimationFrame(() => { raf = 0; paint(); });
  }

  function paint() {
    const want = visibleTags(state);
    for (const el of [...spine.querySelectorAll(".ltag")]) {
      const id = el.dataset.for;
      const t = want.get(id);
      const span = el.previousElementSibling;
      const placed = span?.classList.contains("utt") && span.dataset.uid === id;
      if (!t || !placed || el.dataset.tag !== t.tag) el.remove();
    }
    for (const [id, t] of want) {
      const span = spine.querySelector(`.utt[data-uid="${CSS.escape(id)}"]`);
      if (!span) continue;
      const next = span.nextElementSibling;
      if (next?.classList.contains("ltag") && next.dataset.for === id) continue;
      span.after(chip(t, fresh.delete(id)));
    }
  }

  function chip(t, arriving) {
    const tip = tagTip(t);
    return h("span", {
      class: `ltag${isFunTag(t.tag) ? " ltag-fun" : ""}${arriving ? " arrive" : ""}`,
      dataset: { for: t.utterance_id, tag: t.tag },
      title: tip,
      "aria-label": tip,
      text: t.tag,
    });
  }

  store.on("line_tags", (d) => {
    for (const id of applyEvent(state, d)) fresh.add(id);
    store.emit("line_tags_state", state);
    schedule();
  });
  // A snapshot rebuilds the transcript: re-read tags too (a reconnect may
  // have missed some, and a new session has none).
  store.on("reset", load);
  for (const ev of ["utterance", "split", "speaker"]) store.on(ev, schedule);

  return {
    state: () => state,
    async setLevel(level) {
      const snap = await transport.send("PUT", "/api/collab/line_tags", { level: normalizeLevel(level) });
      if (snap) {
        // Keep tags already drawn; the snapshot carries the full list anyway.
        state = fromSnapshot(snap);
        store.emit("line_tags_state", state);
        schedule();
      }
      return state;
    },
  };
}
