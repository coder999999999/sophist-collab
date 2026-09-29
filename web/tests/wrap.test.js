import { test } from "node:test";
import assert from "node:assert/strict";
import { wrapModel, wrapText, receipt, wordFlavor, dayWord } from "../static/js/logic/wrap.js";

const who = (label, name, isUser = false) => ({ speaker_label: label, display_name: name, is_user: isUser });
const renamed = { L_sam: "Sam (renamed)" };
const helpers = {
  nameOf: (w) => (w.is_user ? "You" : renamed[w.speaker_label] || w.display_name),
  colorOf: (w) => ({ color: `c-${w.speaker_label}`, tint: `t-${w.speaker_label}` }),
  clock: (iso) => (iso ? "20:41" : ""),
};

const WRAP = {
  session_started: "2026-09-29T19:00:00",
  session_ended: "2026-09-29T20:52:00",
  duration_s: 6720,
  topics: 4,
  highlights: [
    { kind: "line_picked_up", ...who("L_alex", "Alex"), value: 6, seconds: null, quote: "The bus is the whole point.", utterance_id: "u9", ts: "2026-09-29T19:41:12" },
    { kind: "best_question", ...who("L_jo", "Jo"), value: 480, seconds: 470, quote: "Wait, why does the bus even matter?", utterance_id: "u2", ts: "x" },
    { kind: "most_words", ...who("L_sam", "Sam"), value: 4812, seconds: null, quote: null, utterance_id: null, ts: null },
    { kind: "last_word", ...who("L_me", "Me", true), value: 0, seconds: null, quote: "Ok but who's bringing snacks.", utterance_id: "u99", ts: "y" },
  ],
  disagreement: {
    a: who("L_sam", "Sam"), b: who("L_alex", "Alex"), turns: 14, topic: "Pineapple on pizza",
    good_sport: { ...who("L_alex", "Alex"), phrase: "fair point", count: 3 },
    receipts: { ...who("L_sam", "Sam"), source: "wikipedia" },
    peacemaker: null,
  },
  complete: true,
};

test("rows carry names, initials, colors, titles and receipts", () => {
  const m = wrapModel(WRAP, helpers);
  assert.equal(m.meta, "Tonight · 1 h 52 min · 4 topics");
  assert.equal(m.pending, false);
  assert.deepEqual(m.rows.map((r) => r.title), ["The line everyone picked up", "Best question", "Most words", "Last word"]);
  const [line, q, words, last] = m.rows;
  assert.equal(line.receipt, "20:41 · others came back to it 6 times");
  assert.equal(line.quote, "The bus is the whole point.");
  assert.equal(q.receipt, "got 8 min of answers");
  assert.equal(words.name, "Sam (renamed)");
  assert.equal(words.initial, "S");
  assert.equal(words.color, "c-L_sam");
  assert.equal(words.receipt, "4,812 words, about a short story");
  assert.equal(last.name, "You");
  assert.equal(last.receipt, "");
});

test("friendly disagreement always ends in a draw", () => {
  const m = wrapModel(WRAP, helpers);
  assert.equal(m.disagreement.title, "Sam (renamed) and Alex went back and forth 14 times about pineapple on pizza.");
  assert.equal(m.disagreement.detail, "Alex said “fair point” 3 times. Sam (renamed) brought receipts from Wikipedia. Called a draw.");
  const bare = wrapModel({ ...WRAP, disagreement: { ...WRAP.disagreement, topic: "", good_sport: null, receipts: null, peacemaker: who("L_rio", "Rio") } }, helpers);
  assert.equal(bare.disagreement.title, "Sam (renamed) and Alex went back and forth 14 times.");
  assert.equal(bare.disagreement.detail, "Rio changed the subject. Called a draw.");
  assert.equal(wrapModel({ ...WRAP, disagreement: null }, helpers).disagreement, null);
});

test("empty, missing or unknown highlights", () => {
  assert.equal(wrapModel(null, helpers), null);
  assert.equal(wrapModel({}, helpers), null);
  assert.equal(wrapModel({ ...WRAP, highlights: [] }, helpers), null);
  const m = wrapModel({ ...WRAP, highlights: [{ kind: "future_kind", ...who("a", "A"), value: 1 }, WRAP.highlights[2]] }, helpers);
  assert.equal(m.rows.length, 1);
  const noQuote = wrapModel({ ...WRAP, highlights: [{ ...WRAP.highlights[0], quote: "  " }] }, helpers);
  assert.equal(noQuote.rows[0].quote, null);
  assert.equal(noQuote.rows[0].receipt, "others came back to it 6 times");
});

test("pending while the model pick is out", () => {
  assert.equal(wrapModel({ ...WRAP, complete: false }, helpers).pending, true);
});

test("receipts: units, singulars and short durations", () => {
  assert.equal(receipt({ kind: "best_question", value: 140, seconds: 30 }), "got 140 words of answers");
  assert.equal(receipt({ kind: "longest_turn", value: 180, seconds: 221 }), "talked for about 4 min straight");
  assert.equal(receipt({ kind: "longest_turn", value: 160, seconds: null }), "160 words in one go");
  assert.equal(receipt({ kind: "topic_starter", value: 3 }, 4), "kicked off 3 of 4 topics");
  assert.equal(receipt({ kind: "topic_starter", value: 2 }, 0), "kicked off 2 topics");
  assert.equal(receipt({ kind: "icebreaker", value: 42 }), "broke a 42-second silence");
  assert.equal(receipt({ kind: "icebreaker", value: 300 }), "broke a 5-minute silence");
  assert.equal(receipt({ kind: "line_picked_up", value: 1 }), "others came back to it 1 time");
  assert.equal(receipt({ kind: "actually", value: 19 }), "said “actually” 19 times");
  assert.equal(receipt({ kind: "sparked_lookups", value: 5 }), "sent us looking things up 5 times");
});

test("word flavor buckets", () => {
  assert.equal(wordFlavor(600), "about a long email");
  assert.equal(wordFlavor(2000), "about a blog post");
  assert.equal(wordFlavor(4812), "about a short story");
  assert.equal(wordFlavor(9000), "about a magazine feature");
  assert.equal(wordFlavor(20000), "about a novella chapter");
});

test("day word by local hour", () => {
  assert.equal(dayWord("2026-09-29T09:00:00"), "This morning");
  assert.equal(dayWord("2026-09-29T14:00:00"), "This afternoon");
  assert.equal(dayWord("2026-09-29T23:00:00"), "Tonight");
  assert.equal(dayWord("2026-09-30T02:00:00"), "Tonight");
  assert.equal(dayWord("nope"), "This session");
});

test("copy as text", () => {
  const text = wrapText(wrapModel(WRAP, helpers));
  assert.equal(text.split("\n")[0], "That's a wrap · Tonight · 1 h 52 min · 4 topics");
  assert.match(text, /^Jo: Best question: “Wait, why does the bus even matter\?” \(got 8 min of answers\)$/m);
  assert.match(text, /^Sam \(renamed\): Most words \(4,812 words, about a short story\)$/m);
  assert.match(text, /^You: Last word: “Ok but who's bringing snacks\.”$/m);
  assert.match(text, /^Friendly disagreement: .* Called a draw\.$/m);
  assert.equal(wrapText(null), "");
});
