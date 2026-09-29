import { test } from "node:test";
import assert from "node:assert/strict";

// store.js pulls in dom.js, which touches window/document at import time.
const noop = () => {};
globalThis.window ??= { matchMedia: () => ({ matches: false, addEventListener: noop }), addEventListener: noop };
globalThis.document ??= { addEventListener: noop, getElementById: () => null };
const { createStore } = await import("../static/js/store.js");

const utt = (id, label, name, text) => ({ id, speaker_label: label, display_name: name, text, timestamp: "2026-09-29T12:00:00Z", source: "loopback", is_user: false });

test("a speaker merge moves name and color to the surviving speaker", () => {
  const store = createStore();
  store.reset({ initial: true, utterances: [utt("u1", "Speaker_A", "Alice", "hello there everyone"), utt("u2", "Speaker_C", "Speaker C", "hi")], plays: [] });
  store.apply("speaker.merged", { src_label: "Speaker_C", dst_label: "Speaker_A", dst_display: "Alice" });
  const u2 = store.uttById.get("u2");
  assert.equal(u2.speaker_label, "Speaker_A");
  assert.equal(store.speakerName(u2), "Alice");
  const beat = store.beatOfUtterance("u2");
  assert.equal(beat.speaker, "Speaker_A");
  assert.equal(beat.label, "Speaker_A");
});
