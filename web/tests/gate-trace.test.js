import { test } from "node:test";
import assert from "node:assert/strict";
import { beatReason, gateHeadline, gateScores, gateStats } from "../static/js/logic/gate-trace.js";

const skipped = {
  ok: true, total_ms: 150, outcome: "skipped", wrote: [],
  mode: { choice: "casual", confidence: 0.93 },
  beat_break: { score: 0.12, threshold: 0.6, gap_ok: true, first_topic: false },
  picked: { lookups: [], source: null, play: null },
};
const looked = {
  ok: true, total_ms: 210, outcome: "text", wrote: ["lookup"],
  beat_break: { score: 0.7, threshold: 0.6, gap_ok: false, first_topic: false },
  picked: { lookups: ["u2"], source: "web", play: { kind: "ask", line_id: "u3" } },
  lookup_threshold: 0.5, play_threshold: 0.6,
  terms: [{ line_id: "u2", term: "Kafka", score: 0.4, passed: false }, { line_id: "u2", term: "Postgres", score: 0.9, passed: true }],
  claims: [{ line_id: "u2", score: 0.2, passed: false }],
  plays: [{ kind: "remind", line_id: "u3", score: 0.8, allowed: false, passed: false }, { kind: "ask", line_id: "u3", score: 0.7, allowed: true, passed: true }],
};
const failed = { ok: false, error: "timeout", total_ms: 3000, outcome: "fallback" };

test("stats count outcomes and take p50 from successful calls only", () => {
  const s = gateStats([skipped, looked, failed, skipped]);
  assert.deepEqual([s.calls, s.text, s.skipped, s.fallback], [4, 1, 2, 1]);
  assert.equal(s.skipRate, 0.5);
  assert.equal(s.p50, 150);
  assert.equal(gateStats([]).p50, null);
});

test("headline names outcome, mode, beat score and picks", () => {
  const h = gateHeadline(skipped);
  assert.equal(h.label, "skipped");
  assert.deepEqual(h.bits, ["mode casual 93%", "beat 0.12/0.60"]);
  const l = gateHeadline(looked);
  assert.ok(l.bits.includes("1 lookup → web"));
  assert.ok(l.bits.includes("play ask @u3"));
  assert.equal(gateHeadline(failed).error, "timeout");
});

test("beat reason explains the gap rule", () => {
  assert.match(beatReason(looked.beat_break), /too soon/);
  assert.match(beatReason(skipped.beat_break), /under threshold/);
  assert.match(beatReason({ first_topic: true }), /first topic/);
});

test("scores group terms, claims, plays and flag disallowed kinds", () => {
  const rows = gateScores(looked);
  assert.deepEqual(rows.map((r) => `${r.group}:${r.label}`), ["term:Postgres", "term:Kafka", "claim:factual claim", "play:remind", "play:ask"]);
  assert.equal(rows[3].note, "kind not allowed in this mode");
  assert.equal(rows[4].threshold, 0.6);
});
