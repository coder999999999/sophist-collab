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

import { partialPlacement, PARTIAL_JOIN_MS } from "../static/js/logic/transcript.js";

const base = { stream: "loopback", isUser: false, speaking: null, now: 100_000 };
const last = { source: "loopback", isUser: false, closed: false, lastTs: 95_000, name: "Alice" };

test("a partial continues the newest open turn on the same stream", () => {
  assert.equal(partialPlacement({ ...base, last }), "append");
});

test("otherwise it gets its own pending turn", () => {
  assert.equal(partialPlacement({ ...base, last: null }), "pending");
  assert.equal(partialPlacement({ ...base, last: { ...last, closed: true } }), "pending");
  assert.equal(partialPlacement({ ...base, last: { ...last, source: "mic" } }), "pending");
  assert.equal(partialPlacement({ ...base, isUser: true, last }), "pending");
  assert.equal(partialPlacement({ ...base, last: { ...last, lastTs: base.now - PARTIAL_JOIN_MS - 1 } }), "pending");
  assert.equal(partialPlacement({ ...base, last: { ...last, lastTs: NaN } }), "pending");
});

test("a different Discord speaker never continues someone else's turn", () => {
  assert.equal(partialPlacement({ ...base, speaking: "Bob", last }), "pending");
  assert.equal(partialPlacement({ ...base, speaking: "Alice", last }), "append");
});

test("with a Discord roster, only an unambiguous match continues a turn", () => {
  // Nobody (or several people) flagged as speaking: we can't tell whose words these are.
  assert.equal(partialPlacement({ ...base, roster: true, speaking: null, last }), "pending");
  assert.equal(partialPlacement({ ...base, roster: true, speaking: "Alice", last }), "append");
  // No roster (plain loopback, no RPC): the recency heuristic is all we have.
  assert.equal(partialPlacement({ ...base, roster: false, speaking: null, last }), "append");
});

test("with the live strip on, a partial never joins anyone's turn", () => {
  assert.equal(partialPlacement({ ...base, strip: true, last }), "strip");
  assert.equal(partialPlacement({ ...base, strip: true, speaking: "Alice", roster: true, last }), "strip");
  assert.equal(partialPlacement({ ...base, strip: true, last: null }), "strip");
});
