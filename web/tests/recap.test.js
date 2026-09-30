import { test } from "node:test";
import assert from "node:assert/strict";
import { recapModel, resolvePseudonyms, ageWords, minutesWords } from "../static/js/logic/recap.js";
import { MODE_WORDS } from "../static/js/modes.js";

const names = { "Speaker A": "siaarzh", "Speaker B": "PabloGFX", You: "You" };
const resolve = (w) => names[w] || w;

test("gist points split into who and text with real names", () => {
  const m = recapModel({ topic: "Streaming", gist: ["Speaker A: thinks it makes sense", "no label here"], open_question: null }, resolve);
  assert.deepEqual(m.bullets, [{ who: "siaarzh", text: "thinks it makes sense" }, { who: "", text: "no label here" }]);
  assert.equal(m.openQuestion, null);
});

test("older backend: no open_question, no gist", () => {
  const m = recapModel({ topic: "Streaming" }, resolve);
  assert.deepEqual(m, { topic: "Streaming", bullets: [], openQuestion: null });
  assert.deepEqual(recapModel(null, resolve), { topic: "", bullets: [], openQuestion: null });
});

test("open question names are resolved inline", () => {
  const m = recapModel({ topic: "t", open_question: "Speaker A: is the lighting on Speaker B real?" }, resolve);
  assert.equal(m.openQuestion, "siaarzh: is the lighting on PabloGFX real?");
  assert.equal(resolvePseudonyms("You and Speaker B", resolve), "You and PabloGFX");
});

test("time words", () => {
  assert.equal(ageWords(5_000), "just now");
  assert.equal(ageWords(40_000), "40 s ago");
  assert.equal(ageWords(185_000), "3 min ago");
  assert.equal(minutesWords(14 * 60_000), "14 min");
  assert.equal(minutesWords(65 * 60_000), "1 h 5 min");
  assert.equal(minutesWords(20_000), "0 min");
});

test("mode words", () => {
  assert.equal(MODE_WORDS.casual, "Casual hangout");
  assert.equal(MODE_WORDS.unknown, "Listening");
});

test("pseudonyms inside a bullet's text are resolved too", () => {
  const m = recapModel({ topic: "t", gist: ["Speaker A: agrees with Speaker B on Friday"] }, resolve);
  assert.deepEqual(m.bullets, [{ who: "siaarzh", text: "agrees with PabloGFX on Friday" }]);
});

test("pseudonyms in the topic title are resolved", () => {
  const m = recapModel({ topic: "Whether to check Speaker A's Twitch stream" }, resolve);
  assert.equal(m.topic, "Whether to check siaarzh's Twitch stream");
});
