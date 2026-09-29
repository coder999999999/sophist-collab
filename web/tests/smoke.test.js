import { test } from "node:test";
import assert from "node:assert/strict";
import { MODE_LABEL } from "../static/js/modes.js";

test("logic modules import under node", () => {
  assert.equal(MODE_LABEL.casual, "casual");
});
