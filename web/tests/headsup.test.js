import { test } from "node:test";
import assert from "node:assert/strict";
import { headsUpMessage } from "../static/js/logic/headsup.js";

test("local-only heads-up says nothing leaves the machine", () => {
  const m = headsUpMessage();
  assert.match(m, /transcribes this call/);
  assert.match(m, /audio isn't/);
  assert.match(m, /Nothing leaves my machine/);
});

test("cloud lanes are named, once each", () => {
  const m = headsUpMessage(["OpenRouter", "OpenRouter", "OpenAI"]);
  assert.match(m, /sent to OpenRouter and OpenAI/);
  assert.doesNotMatch(m, /Nothing leaves/);
});

test("says how long transcripts are kept, or that nothing is saved", () => {
  assert.match(headsUpMessage([], { days: 30 }), /saved there for 30 days; audio isn't/);
  assert.match(headsUpMessage([], { days: 1 }), /for 1 day;/);
  assert.match(headsUpMessage([], { days: 0 }), /saved there; audio isn't/);
  const off = headsUpMessage(["OpenRouter"], { saved: false });
  assert.match(off, /Nothing is saved, transcript or audio/);
  assert.doesNotMatch(off, /saved there/);
  assert.match(off, /sent to OpenRouter/);
});
