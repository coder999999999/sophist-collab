import { test } from "node:test";
import assert from "node:assert/strict";
import { applyCosts, metaParts } from "../static/js/logic/costs.js";

const fmt = { model: (m) => m.split("/").pop(), ms: (n) => `${n} ms`, usd: (n) => `$${n}` };

test("applyCosts sets or clears data-costs", () => {
  const root = { dataset: {} };
  applyCosts(true, root);
  assert.equal(root.dataset.costs, "on");
  applyCosts(false, root);
  assert.equal("costs" in root.dataset, false);
});

test("metaParts keeps provenance visible and splits off model, speed and cost", () => {
  const play = { origin: "tap", model: "google/gemini-3.5-flash", latency_ms: 1800, cost_usd: 0.003 };
  assert.deepEqual(metaParts(play, "Wikipedia", fmt), {
    base: "you asked · Wikipedia",
    stats: "gemini-3.5-flash · 1800 ms · $0.003",
  });
});

test("metaParts leaves out missing pieces", () => {
  assert.deepEqual(metaParts({ latency_ms: 0 }, "", fmt), { base: "", stats: "0 ms" });
  assert.deepEqual(metaParts({}, "web", fmt), { base: "web", stats: "" });
});
