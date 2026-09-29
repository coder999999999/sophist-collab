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
