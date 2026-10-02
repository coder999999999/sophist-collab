import { test } from "node:test";
import assert from "node:assert/strict";
import { prizeTip, confettiBits, prizesByHolder, tagFor, crownHolder, PRIZE_COLORS, PRIZE_LABELS } from "../static/js/logic/prizes.js";

const P = (kind, key, value = 1, extra = {}) => ({ kind, key, speaker_label: key, display_name: key, is_user: false, value, seconds: null, quote: null, ...extra });

test("prizes group by holder in a fixed order; unknown kinds and keyless ones drop", () => {
  const g = prizesByHolder({ prizes: [P("topic_starter", "sam"), P("most_words", "sam"), P("icebreaker", "rio"), P("last_word", "rio"), { kind: "most_words" }] });
  assert.deepEqual([...g.keys()], ["sam", "rio"]);
  assert.deepEqual(g.get("sam").map((p) => p.kind), ["most_words", "topic_starter"]);
  assert.deepEqual(g.get("rio").map((p) => p.kind), ["icebreaker"]);
  assert.equal(prizesByHolder(null).size, 0);
});

test("one prize shows its name; several read as a count unless one was just won", () => {
  assert.deepEqual(tagFor([P("most_words", "sam")]), { text: "Most words", color: "var(--spk-0)" });
  const two = [P("most_words", "sam"), P("topic_starter", "sam"), P("numbers", "sam")];
  assert.deepEqual(tagFor(two), { text: "3 prizes", color: "var(--spk-5)" });
  assert.equal(tagFor(two, "topic_starter").text, "Topic starter");
  assert.equal(tagFor(two, "icebreaker").text, "3 prizes");
});

test("the crown needs two prizes and a clear lead; a tie keeps the wearer", () => {
  const g = (o) => new Map(Object.entries(o).map(([k, n]) => [k, Array.from({ length: n }, () => P("most_words", k))]));
  assert.equal(crownHolder(g({ sam: 1, rio: 1 })), null);
  assert.equal(crownHolder(g({ sam: 2, rio: 1 })), "sam");
  assert.equal(crownHolder(g({ sam: 2, rio: 2 })), null);
  assert.equal(crownHolder(g({ sam: 2, rio: 2 }), "rio"), "rio");
  assert.equal(crownHolder(g({ sam: 3, rio: 2 }), "rio"), "sam");
});

test("hover text says why, and 'so far' for running counts", () => {
  assert.equal(prizeTip(P("most_words", "sam", 1204)), "Most words so far · 1,204 words, about a blog post");
  assert.equal(prizeTip(P("best_question", "jo", 480, { seconds: 190 })), "Best question · got 3 min of answers");
  assert.equal(prizeTip(P("icebreaker", "rio", 40)), "Icebreaker · broke a 40-second silence");
});

test("every live kind has a label; last word does not", () => {
  for (const k of ["best_question", "most_words", "longest_turn", "topic_starter", "most_questions", "sparked_lookups", "icebreaker", "numbers", "actually"]) assert.ok(PRIZE_LABELS[k], k);
  assert.equal(PRIZE_LABELS.last_word, undefined);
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

test("every live prize has a short label and a palette colour", () => {
  for (const k of Object.keys(PRIZE_LABELS)) {
    assert.ok(PRIZE_LABELS[k] && PRIZE_LABELS[k].length <= 15, k);
    assert.match(PRIZE_COLORS[k], /^var\(--spk-\d\)$/, k);
  }
});
