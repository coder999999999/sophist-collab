import { test } from "node:test";
import assert from "node:assert/strict";
import { isBackchannel } from "../static/js/logic/transcript.js";

test("short filler-only lines are backchannels", () => {
  for (const t of ["Mm-hmm.", "Mm-hmm. So", "yeah", "Right, right.", "ok", "uh huh", "Okay cool"]) {
    assert.equal(isBackchannel(t), true, t);
  }
});

test("real content, answers and long lines are not", () => {
  for (const t of ["", "No.", "Yes.", "yeah that works for me", "Right, the schema", "ok let's start", "mm mm mm mm"]) {
    assert.equal(isBackchannel(t), false, t);
  }
});
