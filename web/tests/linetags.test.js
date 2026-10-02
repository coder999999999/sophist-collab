import { test } from "node:test";
import assert from "node:assert/strict";
import {
  LEVELS, LEVEL_HINT, LEVEL_OPTIONS, allowedTags, applyEvent, emptyState, fromSnapshot, isFunTag, normalizeLevel, tagTip, visibleTags,
} from "../static/js/logic/linetags.js";

const SNAP = {
  enabled: true,
  level: "all",
  levels: ["off", "fun", "all"],
  tags: [
    { utterance_id: "u1", tag: "sarcastic", quote: "on a Friday" },
    { utterance_id: "u4", tag: "frustrated", quote: "three times already" },
  ],
};

test("levels match the server and every one has a label and hint", () => {
  assert.deepEqual(LEVELS, ["off", "fun", "all"]);
  assert.deepEqual(LEVEL_OPTIONS.map(([v]) => v), LEVELS);
  for (const l of LEVELS) assert.ok(LEVEL_HINT[l], `hint for ${l}`);
  assert.equal(normalizeLevel("loud"), "off");
});

test("each level allows its own tags", () => {
  assert.deepEqual(allowedTags("off"), []);
  assert.deepEqual(allowedTags("fun"), ["joking", "sarcastic"]);
  assert.deepEqual(allowedTags("all"), ["joking", "sarcastic", "excited", "worried", "frustrated", "unsure"]);
  assert.ok(isFunTag("joking") && !isFunTag("worried"));
});

test("stepping down to fun hides feelings without a server round trip", () => {
  const s = fromSnapshot(SNAP);
  assert.deepEqual([...visibleTags(s).keys()], ["u1", "u4"]);
  s.level = "fun";
  assert.deepEqual([...visibleTags(s).keys()], ["u1"]);
  s.level = "off";
  assert.equal(visibleTags(s).size, 0);
});

test("a switched-off feature shows nothing", () => {
  assert.equal(visibleTags(fromSnapshot({ ...SNAP, enabled: false })).size, 0);
  assert.equal(visibleTags(emptyState()).size, 0);
});

test("events add tags, report only new ones, and carry level changes", () => {
  const s = fromSnapshot(SNAP);
  const added = applyEvent(s, { level: "all", tags: [
    { utterance_id: "u1", tag: "sarcastic", quote: "on a Friday" },
    { utterance_id: "u7", tag: "joking", quote: "my machine" },
    { utterance_id: 7, tag: "joking" },
  ] });
  assert.deepEqual(added, ["u7"]);
  assert.equal(s.byId.size, 3);
  assert.deepEqual(applyEvent(s, { level: "fun", tags: [] }), []);
  assert.equal(s.level, "fun");
});

test("the tip quotes the words that earned the tag", () => {
  assert.equal(tagTip({ tag: "sarcastic", quote: "on a Friday" }), "Tagged sarcastic for “on a Friday”");
  assert.equal(tagTip({ tag: "joking", quote: "" }), "Tagged joking");
});
