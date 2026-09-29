import { test } from "node:test";
import assert from "node:assert/strict";
import { normalizeTheme, applyTheme } from "../static/js/theme.js";

test("normalizeTheme keeps known values and defaults to system", () => {
  assert.equal(normalizeTheme("dark"), "dark");
  assert.equal(normalizeTheme("light"), "light");
  assert.equal(normalizeTheme("system"), "system");
  assert.equal(normalizeTheme(null), "system");
  assert.equal(normalizeTheme("purple"), "system");
});

test("applyTheme sets or clears data-theme", () => {
  const root = { dataset: {} };
  applyTheme("dark", root);
  assert.equal(root.dataset.theme, "dark");
  applyTheme("system", root);
  assert.equal("theme" in root.dataset, false);
});
