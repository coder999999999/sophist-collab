import { test } from "node:test";
import assert from "node:assert/strict";
import { headsUpMessage } from "../static/js/logic/headsup.js";

test("local-only heads-up says nothing leaves the PC", () => {
  const m = headsUpMessage();
  assert.match(m, /transcribes on my PC/);
  assert.match(m, /no audio/);
  assert.match(m, /Nothing leaves my PC/);
});

test("cloud lanes are named, once each", () => {
  const m = headsUpMessage(["OpenRouter", "OpenRouter", "OpenAI"]);
  assert.match(m, /goes to OpenRouter and OpenAI/);
  assert.doesNotMatch(m, /Nothing leaves/);
});

test("says how long transcripts are kept, or that nothing is saved", () => {
  assert.match(headsUpMessage([], { days: 30 }), /keeps the transcript for 30 days, no audio/);
  assert.match(headsUpMessage([], { days: 1 }), /for 1 day,/);
  assert.match(headsUpMessage([], { days: 0 }), /keeps the transcript, no audio/);
  const off = headsUpMessage(["OpenRouter", "TypeSafe Jev"], { saved: false });
  assert.equal(off,
    "FYI, I've got an AI note-taker running (Sophist Collab). It transcribes on my PC and " +
    "keeps no audio or transcript. Text goes to OpenRouter and TypeSafe Jev for the notes. " +
    "Just say if you'd rather I didn't.");
});
