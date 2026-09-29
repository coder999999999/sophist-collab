import { test } from "node:test";
import assert from "node:assert/strict";
import { calloutLook, stripYouCould, suggestLabel, findTerm, pickExpanded } from "../static/js/logic/callouts.js";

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

test("strip the 'You could' lead-in", () => {
  assert.equal(stripYouCould("You could ask what error budget Bob would accept"), "What error budget Bob would accept");
  assert.equal(stripYouCould("You could counter: dual-write takes no long locks"), "Dual-write takes no long locks");
  assert.equal(stripYouCould("Strongest version of your offer"), "Strongest version of your offer");
});

test("labels name who to ask", () => {
  assert.equal(suggestLabel({ kind: "ask" }, "Bob"), "You could ask Bob");
  assert.equal(suggestLabel({ kind: "ask" }, "You"), "You could ask");
  assert.equal(suggestLabel({ kind: "point" }, "Bob"), "You could say");
  assert.equal(suggestLabel({ kind: "counter" }, "Bob"), "Another angle");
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

import { shouldAutoFold, nextCard } from "../static/js/logic/callouts.js";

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
