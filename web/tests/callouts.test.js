import { test } from "node:test";
import assert from "node:assert/strict";
import {
  calloutLook, stripYouCould, sayText, sayLabel, sayWhy, splitLines, isTopicScaffold, RIFF_PROMPT,
  findTerm, pickExpanded, shouldAutoFold, nextCard,
} from "../static/js/logic/callouts.js";

test("kinds map to looks", () => {
  const L = (kind, extra = {}) => calloutLook({ kind, quote: "a b c d e f", ...extra });
  assert.equal(L("fact", { quote: "HDR" }), "term");
  assert.equal(L("explain", { quote: "the stripe webhook bug" }), "term");
  assert.equal(L("fact"), "quiet");
  assert.equal(L("remind"), "earlier");
  assert.equal(L("ask"), "suggest");
  assert.equal(L("point"), "suggest");
  assert.equal(L("scaffold"), "suggest");
  assert.equal(L("counter"), "angle");
  assert.equal(L("steelman"), "angle");
  assert.equal(L("check", { verdict: "contradicts" }), "angle");
  assert.equal(L("check", { verdict: "unclear" }), "angle");
  assert.equal(L("check", { verdict: "supports" }), "quiet");
  assert.equal(L("catchup"), "away");
  assert.equal(L("answer", { parent_id: "p1" }), "thread");
  assert.equal(calloutLook(null), "thread");
});

test("strip the 'You could' lead-in from old-style titles", () => {
  assert.equal(stripYouCould("You could ask what error budget Bob would accept"), "What error budget Bob would accept");
  assert.equal(stripYouCould("You could counter: dual-write takes no long locks"), "Dual-write takes no long locks");
  assert.equal(stripYouCould("You could mention that the retry fix closed it"), "The retry fix closed it");
  assert.equal(stripYouCould("Strongest version of your offer"), "Strongest version of your offer");
});

test("a sayable line comes through untouched", () => {
  const line = "Bob, what error rate would make you comfortable flipping it Friday?";
  assert.equal(sayText({ title: line }), line);
  assert.equal(sayText(null), "");
});

test("labels say who to talk to or what move it is", () => {
  assert.equal(sayLabel({ kind: "ask" }, "Bob"), "Ask Bob");
  assert.equal(sayLabel({ kind: "ask" }, "You"), "Try asking");
  assert.equal(sayLabel({ kind: "ask" }, ""), "Try asking");
  assert.equal(sayLabel({ kind: "point" }, "Bob"), "Try this");
  assert.equal(sayLabel({ kind: "counter" }, "Bob"), "Push back on Bob");
  assert.equal(sayLabel({ kind: "counter" }, "You"), "Push back");
  assert.equal(sayLabel({ kind: "steelman" }, "Bob"), "Sharpen it");
  assert.equal(sayLabel({ kind: "scaffold" }, "Bob"), "Ways in");
  assert.equal(sayLabel({ kind: "check" }, "Bob"), "Worth a check");
});

test("the why is the body only when it is one short line", () => {
  assert.equal(sayWhy({ body: "he named the risk, not a number" }), "he named the risk, not a number");
  assert.equal(sayWhy({ body: "1. one\n2. two" }), "");
  assert.equal(sayWhy({ body: "x".repeat(121) }), "");
  assert.equal(sayWhy({ body: "" }), "");
  assert.equal(sayWhy(null), "");
});

test("bodies split into lines with markers dropped", () => {
  assert.deepEqual(splitLines("1. one\n2) two\n3. three"), { numbered: true, lines: ["one", "two", "three"] });
  assert.deepEqual(splitLines("- a\n• b"), { numbered: false, lines: ["a", "b"] });
  assert.deepEqual(splitLines("just one"), { numbered: false, lines: ["just one"] });
  assert.deepEqual(splitLines(""), { numbered: false, lines: [] });
});

test("riff asks for the same point another way", () => {
  assert.match(RIFF_PROMPT, /another way to say this/);
  assert.match(RIFF_PROMPT, /first person/);
});

test("findTerm matches whole words, ignoring case and punctuation", () => {
  const text = "Yes, because it's H.D.R. no, because it's HDR and the Stripe webhook-bug";
  const r = findTerm(text, "hdr");
  assert.equal(text.slice(r.start, r.end), "HDR");
  const r2 = findTerm(text, "stripe webhook bug");
  assert.equal(text.slice(r2.start, r2.end), "Stripe webhook-bug");
  assert.equal(findTerm("HDRI is different", "HDR"), null);
  assert.equal(findTerm("anything", ""), null);
});

test("one card open: the newest fresh, undismissed one", () => {
  const now = 1_000_000;
  const cards = [
    { id: "a", ts: now - 60_000, dismissed: false },
    { id: "b", ts: now - 30_000, dismissed: false },
    { id: "c", ts: now - 10_000, dismissed: true },
  ];
  assert.equal(pickExpanded(cards, now, 300_000), "b");
  assert.equal(pickExpanded([{ id: "x", ts: now - 400_000, dismissed: false }], now, 300_000), null);
  assert.equal(pickExpanded([], now, 300_000), null);
});

test("only an auto-opened card folds itself when it goes stale", () => {
  assert.equal(shouldAutoFold({ id: "a", stale: true, userOpened: false }), true);
  assert.equal(shouldAutoFold({ id: "a", stale: true, userOpened: true }), false);
  assert.equal(shouldAutoFold({ id: "a", stale: false, userOpened: false }), false);
  assert.equal(shouldAutoFold({ id: null, stale: true, userOpened: false }), false);
});

test("Another steps to the next older card of the same look, wrapping, skipping dismissed", () => {
  const cards = [
    { id: "s1", look: "suggest", dismissed: false },
    { id: "a1", look: "angle", dismissed: false },
    { id: "s2", look: "suggest", dismissed: true },
    { id: "s3", look: "suggest", dismissed: false },
  ];
  assert.equal(nextCard(cards, "s3"), "s1");
  assert.equal(nextCard(cards, "s1"), "s3");
  assert.equal(nextCard(cards, "a1"), null);
  assert.equal(nextCard(cards, "zz"), null);
});

test("a scaffold with no quote is a chime-in on the topic", () => {
  assert.equal(isTopicScaffold({ kind: "scaffold", quote: "" }), true);
  assert.equal(isTopicScaffold({ kind: "scaffold" }), true);
  assert.equal(isTopicScaffold({ kind: "scaffold", quote: "staging traffic" }), false);
  assert.equal(isTopicScaffold({ kind: "ask", quote: "" }), false);
});
