import { test } from "node:test";
import assert from "node:assert/strict";
import { createTyper, retarget, advance, shownText, wordDelay } from "../static/js/logic/typing.js";

function typeAll(t) {
  while (advance(t)) { /* show every word */ }
  return t;
}

test("a new partial queues its words; nothing is shown until advanced", () => {
  const t = retarget(createTyper(), "so what if");
  assert.equal(shownText(t), "");
  assert.equal(advance(t), true);
  assert.equal(shownText(t), "so");
  typeAll(t);
  assert.equal(shownText(t), "so what if");
  assert.equal(advance(t), false);
});

test("a longer partial keeps the words already shown and queues the rest", () => {
  const t = typeAll(retarget(createTyper(), "so what if"));
  retarget(t, "so what if we do");
  assert.equal(shownText(t), "so what if");
  advance(t);
  assert.equal(shownText(t), "so what if we");
});

test("a revised word is dropped and re-typed from the point of change", () => {
  const t = typeAll(retarget(createTyper(), "a five percent can"));
  retarget(t, "a five percent candidate for");
  assert.equal(shownText(t), "a five percent");
  advance(t);
  assert.equal(shownText(t), "a five percent candidate");
});

test("case and punctuation fixes are not revisions: the newer spelling shows in place", () => {
  const t = typeAll(retarget(createTyper(), "so what if we"));
  retarget(t, "So, what if we do?");
  assert.equal(shownText(t), "So, what if we");
  typeAll(t);
  assert.equal(shownText(t), "So, what if we do?");
});

test("a shorter partial trims what is shown", () => {
  const t = typeAll(retarget(createTyper(), "we finished the dry run"));
  retarget(t, "we finished");
  assert.equal(shownText(t), "we finished");
  assert.equal(advance(t), false);
});

test("empty or whitespace text clears the typer", () => {
  const t = typeAll(retarget(createTyper(), "hello there"));
  retarget(t, "   ");
  assert.equal(shownText(t), "");
  assert.equal(advance(t), false);
});

test("word delay spreads the queue over the budget, within sane bounds", () => {
  assert.equal(wordDelay(4, 600), 110);   // 120 ms/word is too slow to feel live: capped
  assert.equal(wordDelay(20, 600), 35);   // never faster than a fast typist
  assert.equal(wordDelay(6, 600), 80);    // 600 * 0.8 / 6
  assert.equal(wordDelay(0, 600), 35);
});
