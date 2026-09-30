import { test } from "node:test";
import assert from "node:assert/strict";
import { createTyper, retarget, advance, shownText, wordDelay } from "../static/js/logic/typing.js";

function typeAll(t) {
  while (advance(t)) { /* show every word */ }
  return t;
}

// Feed a partial and reveal everything it unlocked.
function feed(t, text) {
  return typeAll(retarget(t, text));
}

test("words show only once two consecutive partials agree on them", () => {
  const t = createTyper();
  feed(t, "so what");
  assert.equal(shownText(t), "");            // a lone hypothesis proves nothing yet
  retarget(t, "so what if");
  assert.equal(shownText(t), "");            // queued, not shown, until advanced
  assert.equal(advance(t), true);
  assert.equal(shownText(t), "so");
  typeAll(t);
  assert.equal(shownText(t), "so what");     // "if" is still unconfirmed
  assert.equal(advance(t), false);
  feed(t, "so what if we");
  assert.equal(shownText(t), "so what if");
});

test("a disagreement holds the line instead of re-typing it", () => {
  const t = createTyper();
  feed(t, "so it's");
  feed(t, "so it's fine");
  assert.equal(shownText(t), "so it's");
  feed(t, "so it's not literally");          // disagrees with "fine": nothing new is shown
  assert.equal(shownText(t), "so it's");
  feed(t, "so it's not literally with");     // now two in a row agree
  assert.equal(shownText(t), "so it's not literally");
});

test("an agreed revision re-types from the word that changed", () => {
  const t = createTyper();
  feed(t, "a five percent can");
  feed(t, "a five percent can do");
  assert.equal(shownText(t), "a five percent can");
  feed(t, "a five percent candidate");
  feed(t, "a five percent candidate for");
  assert.equal(shownText(t), "a five percent candidate");
});

test("case and punctuation fixes are not revisions: the newer spelling shows in place", () => {
  const t = createTyper();
  feed(t, "so what if we");
  feed(t, "so what if we do");
  assert.equal(shownText(t), "so what if we");
  retarget(t, "So, what if we do?");
  assert.equal(shownText(t), "So, what if we");
  typeAll(t);
  assert.equal(shownText(t), "So, what if we do?");
});

test("the final utterance is applied whole, no agreement needed", () => {
  const t = createTyper();
  feed(t, "so it's");
  feed(t, "so it's fine");
  retarget(t, "So it's not literally with the opus.", true);
  assert.equal(shownText(t), "So it's");
  typeAll(t);
  assert.equal(shownText(t), "So it's not literally with the opus.");
});

test("empty or whitespace text clears the typer", () => {
  const t = createTyper();
  feed(t, "hello there");
  feed(t, "hello there friend");
  assert.equal(shownText(t), "hello there");
  retarget(t, "   ");
  assert.equal(shownText(t), "");
  assert.equal(advance(t), false);
});

test("word delay paces the queue at speaking speed, within sane bounds", () => {
  assert.equal(wordDelay(2, 600), 300);   // 600 / 2: one word per 300 ms
  assert.equal(wordDelay(1, 600), 450);   // a lone word waits, capped so the line never stalls
  assert.equal(wordDelay(8, 400), 250);   // a burst after skipped ticks catches up, but no faster than reading pace
  assert.equal(wordDelay(0, 400), 250);
});
