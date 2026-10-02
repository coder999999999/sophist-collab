import { test } from "node:test";
import assert from "node:assert/strict";
import { pushTopic, historyFromSnapshot, previousTopic, TOPIC_HISTORY } from "../static/js/logic/topics.js";

const t = (topic, extra = {}) => ({ topic, beat_break: false, anchor_utterance_id: "u1", ts: "t", ...extra });

test("first topic starts the list without counting as a change", () => {
  const r = pushTopic([], t("Greetings", { ts: "t1" }));
  assert.equal(r.change, "none");
  assert.deepEqual(r.history, [{ topic: "Greetings", ts: "t1", anchor_utterance_id: "u1", beat_break: false }]);
});

test("same text again is a no-op and keeps the same array", () => {
  const h = pushTopic([], t("Atlas")).history;
  const r = pushTopic(h, t("Atlas", { beat_break: true, anchor_utterance_id: "u9" }));
  assert.equal(r.change, "none");
  assert.equal(r.history, h);
});

test("new text without a beat break rewrites the last entry and keeps its time", () => {
  const h = pushTopic([], t("Greetings", { ts: "t1" })).history;
  const r = pushTopic(h, t("Atlas migration", { ts: "t2", anchor_utterance_id: "u5" }));
  assert.equal(r.change, "reword");
  assert.deepEqual(r.history, [{ topic: "Atlas migration", ts: "t1", anchor_utterance_id: "u1", beat_break: false }]);
  assert.equal(h[0].topic, "Greetings", "input is not mutated");
});

test("a beat break with new text appends a new subject", () => {
  let h = pushTopic([], t("Atlas")).history;
  const r = pushTopic(h, t("Rollback", { beat_break: true, anchor_utterance_id: "u9", ts: "t9" }));
  assert.equal(r.change, "new");
  h = r.history;
  assert.deepEqual(h.map((e) => e.topic), ["Atlas", "Rollback"]);
  assert.equal(previousTopic(h).topic, "Atlas");
  assert.equal(previousTopic(h.slice(0, 1)), null);
  assert.equal(previousTopic(null), null);
});

test("empty topics are ignored and the list is capped", () => {
  assert.equal(pushTopic([], { topic: "" }).change, "none");
  assert.deepEqual(pushTopic(undefined, null).history, []);
  let h = [];
  for (let i = 0; i < TOPIC_HISTORY + 3; i++) h = pushTopic(h, t(`s${i}`, { beat_break: true })).history;
  assert.equal(h.length, TOPIC_HISTORY);
  assert.equal(h[h.length - 1].topic, `s${TOPIC_HISTORY + 2}`);
});

test("snapshot: server list wins, older backend seeds from the current topic", () => {
  const server = [{ topic: "A", ts: "1" }, { topic: "" }, null, { topic: "B", ts: "2" }];
  assert.deepEqual(historyFromSnapshot(server, t("B")).map((e) => e.topic), ["A", "B"]);
  assert.deepEqual(historyFromSnapshot(undefined, t("B")).map((e) => e.topic), ["B"]);
  assert.deepEqual(historyFromSnapshot(undefined, null), []);
});
