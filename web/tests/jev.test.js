import { test } from "node:test";
import assert from "node:assert/strict";
import { jevCloudLane, jevPatch, jevSwitch } from "../static/js/logic/jev.js";

const base = { jev: { enabled: false, available: true, reason: null, model: "jev-1.13.0", label: "TypeSafe Jev", cloud: true } };
const on = { jev: { ...base.jev, enabled: true } };

test("hidden when the backend has no gate", () => {
  assert.equal(jevSwitch({}, true).shown, false);
  assert.equal(jevPatch({}, true, true), null);
});

test("needs consent before it can be ticked", () => {
  const sw = jevSwitch(base, false);
  assert.equal(sw.disabled, true);
  assert.match(sw.note, /cloud models/);
  assert.equal(jevSwitch(base, true).disabled, false);
});

test("unavailable shows the key reason", () => {
  const s = { jev: { ...base.jev, available: false, reason: "Set the TYPESAFE_API_KEY environment variable." } };
  const sw = jevSwitch(s, true);
  assert.equal(sw.disabled, true);
  assert.match(sw.note, /TYPESAFE_API_KEY/);
});

test("patch only when the switch changes", () => {
  assert.deepEqual(jevPatch(base, true, true), { enabled: true });
  assert.equal(jevPatch(base, false, true), null);
  assert.deepEqual(jevPatch(on, false, true), { enabled: false });
  // Unticking consent turns it off too.
  assert.deepEqual(jevPatch(on, true, false), { enabled: false });
});

test("cloud disclosure names the gate only when on", () => {
  assert.equal(jevCloudLane(base), null);
  assert.deepEqual(jevCloudLane(on), { lane: "gate", provider: "typesafe", label: "TypeSafe Jev" });
});
