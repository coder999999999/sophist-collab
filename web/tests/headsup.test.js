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

test("audio clips are mentioned only while they're kept", () => {
  assert.match(headsUpMessage([], { audio: false, retention_days: 30 }), /audio isn't/);
  const m = headsUpMessage([], { audio: true, retention_days: 30 });
  assert.doesNotMatch(m, /audio isn't/);
  assert.match(m, /Transcripts and audio clips are saved there/);
  assert.match(m, /kept for 30 days/);
  assert.match(m, /Nothing leaves my machine/);
});
