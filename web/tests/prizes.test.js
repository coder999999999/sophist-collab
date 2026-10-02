import { test } from "node:test";
import assert from "node:assert/strict";
import { prizePlan, prizeTip, confettiBits, PRIZE_ICONS, PRIZE_COLORS, PRIZE_LABELS } from "../static/js/logic/prizes.js";

const P = (kind, key, value = 1, extra = {}) => ({ kind, key, speaker_label: key, display_name: key, is_user: false, value, seconds: null, quote: null, ...extra });

test("new prizes are placed; only server-flagged ones celebrate", () => {
  const plan = prizePlan(new Map(), { prizes: [P("most_words", "sam", 600), P("icebreaker", "rio", 40)], changed: ["most_words"] });
  assert.deepEqual(plan.place.map((x) => [x.prize.kind, x.celebrate]), [["most_words", true], ["icebreaker", false]]);
  assert.deepEqual(plan.update, []);
  assert.deepEqual(plan.drop, []);
});

test("same holder updates in place; a new holder moves; gone prizes drop", () => {
  const current = new Map([["most_words", "sam"], ["most_questions", "jo"], ["numbers", "alex"]]);
  const plan = prizePlan(current, { prizes: [P("most_words", "sam", 900), P("most_questions", "rio", 6)], changed: ["most_questions"] });
  assert.deepEqual(plan.update.map((p) => p.kind), ["most_words"]);
  assert.deepEqual(plan.place.map((x) => [x.prize.kind, x.prize.key, x.celebrate]), [["most_questions", "rio", true]]);
  assert.deepEqual(plan.drop, ["numbers"]);
});

test("unknown kinds, missing keys and empty payloads are ignored", () => {
  const plan = prizePlan(new Map(), { prizes: [P("last_word", "sam"), P("future", "sam"), { kind: "most_words" }] });
  assert.deepEqual(plan, { place: [], update: [], drop: [] });
  assert.deepEqual(prizePlan(new Map([["actually", "x"]]), null).drop, ["actually"]);
});

test("hover text says why, and 'so far' for running counts", () => {
  assert.equal(prizeTip(P("most_words", "sam", 1204)), "Most words so far · 1,204 words, about a blog post");
  assert.equal(prizeTip(P("best_question", "jo", 480, { seconds: 190 })), "Best question · got 3 min of answers");
  assert.equal(prizeTip(P("icebreaker", "rio", 40)), "Icebreaker · broke a 40-second silence");
});

test("every live kind has an icon; last word does not", () => {
  for (const k of ["best_question", "most_words", "longest_turn", "topic_starter", "most_questions", "sparked_lookups", "icebreaker", "numbers", "actually"]) assert.ok(PRIZE_ICONS[k], k);
  assert.equal(PRIZE_ICONS.last_word, undefined);
});

test("confetti is a 36-piece burst within ~90px", () => {
  let s = 0.1;
  const rand = () => (s = (s * 9301 + 0.49297) % 1);
  const bits = confettiBits(undefined, rand);
  assert.equal(bits.length, 36);
  for (const b of bits) {
    const d = Math.hypot(b.x, b.y + 20);
    assert.ok(d >= 35 && d <= 91, JSON.stringify(b));
    assert.ok(b.color.startsWith("var(--"));
  }
});

test("every live prize has its own short label and a palette colour", () => {
  for (const k of Object.keys(PRIZE_ICONS)) {
    assert.ok(PRIZE_LABELS[k] && PRIZE_LABELS[k].length <= 15, k);
    assert.match(PRIZE_COLORS[k], /^var\(--spk-\d\)$/, k);
  }
});
