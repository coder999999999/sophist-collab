import { test } from "node:test";
import assert from "node:assert/strict";
import { SECTIONS, normalizeSection, sectionForKey } from "../static/js/logic/settings-nav.js";

test("unknown or missing section falls back to the first", () => {
  assert.equal(normalizeSection("models"), "models");
  assert.equal(normalizeSection("persona"), SECTIONS[0].id);
  assert.equal(normalizeSection(null), SECTIONS[0].id);
});

test("arrow keys move through the list and wrap", () => {
  const first = SECTIONS[0].id;
  const last = SECTIONS.at(-1).id;
  assert.equal(sectionForKey(first, "ArrowDown"), SECTIONS[1].id);
  assert.equal(sectionForKey(first, "ArrowRight"), SECTIONS[1].id);
  assert.equal(sectionForKey(first, "ArrowUp"), last);
  assert.equal(sectionForKey(last, "ArrowDown"), first);
  assert.equal(sectionForKey(SECTIONS[2].id, "ArrowLeft"), SECTIONS[1].id);
  assert.equal(sectionForKey(SECTIONS[2].id, "Home"), first);
  assert.equal(sectionForKey(first, "End"), last);
  assert.equal(sectionForKey(first, "Enter"), null);
});
