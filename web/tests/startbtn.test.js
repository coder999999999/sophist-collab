import { test } from "node:test";
import assert from "node:assert/strict";
import { nextPending, startButtonState } from "../static/js/logic/startbtn.js";

test("idle offers Start", () => {
  assert.deepEqual(startButtonState({}), { label: "Start", aria: "Start listening", disabled: false, live: false });
});

test("listening offers Stop", () => {
  assert.deepEqual(startButtonState({ listening: true }), { label: "Stop", aria: "Stop listening", disabled: false, live: true });
});

test("a start in flight says Starting…, not Start, even once the state flips", () => {
  for (const listening of [false, true]) {
    const s = startButtonState({ listening, pending: "start" });
    assert.equal(s.label, "Starting…");
    assert.equal(s.aria, "Starting to listen");
    assert.equal(s.disabled, true);
  }
});

test("a stop in flight says Stopping…", () => {
  for (const listening of [false, true]) {
    const s = startButtonState({ listening, pending: "stop" });
    assert.equal(s.label, "Stopping…");
    assert.equal(s.disabled, true);
  }
});

test("reconnecting wins over everything", () => {
  for (const listening of [false, true]) {
    for (const pending of [null, "start", "stop"]) {
      const s = startButtonState({ listening, pending, reconnecting: true });
      assert.equal(s.label, "Reconnecting…");
      assert.equal(s.disabled, true);
      assert.equal(s.live, false);
    }
  }
});

test("the accessible name starts with the visible label's verb", () => {
  for (const listening of [false, true]) {
    for (const pending of [null, "start", "stop"]) {
      for (const reconnecting of [false, true]) {
        const { label, aria } = startButtonState({ listening, pending, reconnecting });
        assert.ok(aria.toLowerCase().startsWith(label.replace("…", "").toLowerCase()), `${label} vs ${aria}`);
      }
    }
  }
});

test("pending direction is fixed when the request starts", () => {
  let p = nextPending(null, { busy: true, listening: false });
  assert.equal(p, "start");
  p = nextPending(p, { busy: true, listening: true }); // capture.state landed mid-request
  assert.equal(p, "start");
  assert.equal(nextPending(p, { busy: false, listening: true }), null);
  assert.equal(nextPending(null, { busy: true, listening: true }), "stop");
});
