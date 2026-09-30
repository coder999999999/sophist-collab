import { test } from "node:test";
import assert from "node:assert/strict";
import { DEFAULT_TONE, TONES, TONE_HINT, TONE_LABEL, effectiveTone } from "../static/js/modes.js";

test("tone set is small and fully labelled", () => {
  assert.deepEqual(TONES, ["straight", "playful", "dry", "sharp"]);
  for (const t of TONES) {
    assert.ok(TONE_LABEL[t], `label for ${t}`);
    assert.ok(TONE_HINT[t], `hint for ${t}`);
  }
});

test("effectiveTone: override beats topic, topic beats default", () => {
  assert.deepEqual(effectiveTone({ goal: {}, topic: null }), { tone: DEFAULT_TONE, manual: false, conf: 0 });
  assert.deepEqual(
    effectiveTone({ goal: { tone_override: null }, topic: { tone: "dry", tone_confidence: 0.7, tone_source: "auto" } }),
    { tone: "dry", manual: false, conf: 0.7 });
  assert.deepEqual(
    effectiveTone({ goal: { tone_override: "sharp" }, topic: { tone: "dry", tone_confidence: 0.7, tone_source: "auto" } }),
    { tone: "sharp", manual: true, conf: 1 });
  // A topic the server already marked as user-pinned reads as manual even before the goal arrives.
  assert.deepEqual(
    effectiveTone({ goal: {}, topic: { tone: "playful", tone_source: "user" } }),
    { tone: "playful", manual: true, conf: 1 });
  // Old topic rows without a tone fall back to the default.
  assert.deepEqual(effectiveTone({ goal: {}, topic: { mode: "casual" } }), { tone: DEFAULT_TONE, manual: false, conf: 0 });
});
