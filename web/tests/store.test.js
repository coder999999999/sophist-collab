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

test("recap names survive the speaker's lines leaving the ring", () => {
  const store = createStore();
  store.reset({ initial: true, utterances: [utt("u1", "Discord_1", "Alice", "hello there everyone")], plays: [] });
  store.apply("collab.topic", { topic: "Atlas", speakers: { "Speaker A": "Discord_1" } });
  store.reset({ utterances: [utt("u9", "Discord_2", "Bob", "later line from bob")], plays: [], topic: store.topic });
  assert.equal(store.resolveSpeaker("Speaker A"), "Alice");
});

test("card titles resolve pseudonyms from the play's own speaker map", () => {
  const store = createStore();
  store.reset({ initial: true, utterances: [utt("u1", "Discord_1", "Alice", "hello there everyone")], plays: [] });
  store.apply("collab.play", { id: "p1", kind: "suggest", title: "Ask Speaker A about the rollback", speakers: { "Speaker A": "Discord_1" } });
  assert.equal(store.resolveText(store.plays.get("p1").title), "Ask Alice about the rollback");
});

test("a voice Discord names late takes the name in lines and recap", () => {
  const store = createStore();
  store.reset({ initial: true, utterances: [utt("u1", "Speaker_A", "Speaker_A", "already talking when we connected")], plays: [] });
  store.apply("collab.topic", { topic: "Speaker A's view on switching models", speakers: { "Speaker A": "Speaker_A" } });
  store.apply("speaker.merged", { src_label: "Speaker_A", dst_label: "Discord_7", dst_display: "Sy" });
  assert.equal(store.resolveText(store.topic.topic), "Sy's view on switching models");
  assert.equal(store.speakerName(store.uttById.get("u1")), "Sy");
  assert.equal(store.uttById.get("u1").speaker_label, "Discord_7");
});

test("a late Discord rename updates names already resolved", () => {
  const store = createStore();
  store.reset({ initial: true, utterances: [utt("u1", "Discord_1", "Discord user …0001", "hello there everyone")], plays: [] });
  store.apply("collab.topic", { topic: "Atlas", speakers: { "Speaker A": "Discord_1" } });
  store.apply("speaker.renamed", { speaker_label: "Discord_1", display_name: "Alice" });
  assert.equal(store.resolveText("Speaker A wants to ship Friday"), "Alice wants to ship Friday");
  assert.equal(store.speakerName(store.uttById.get("u1")), "Alice");
});
