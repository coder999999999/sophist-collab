import { test } from "node:test";
import assert from "node:assert/strict";
import { createTalkHold, memberNamed, memberOf, presenceFrom, speakingName } from "../static/js/logic/presence.js";

const members = [
  { user_id: "1", display: "siaarzh", speaking: false },
  { user_id: "2", display: "PabloGFX", speaking: true },
  { user_id: "3", display: "n060dy", speaking: false },
  { user_id: "4", username: "quiet1", display: "", speaking: false },
  { user_id: "5", display: "quiet2", speaking: false },
];

test("discord members: speaker first, then most recent speech, capped at four", () => {
  const recent = [{ name: "n060dy" }, { name: "siaarzh" }];
  const r = presenceFrom({ members, recent });
  assert.deepEqual(r.people.map((p) => p.name), ["PabloGFX", "siaarzh", "n060dy", "quiet1"]);
  assert.equal(r.people[0].speaking, true);
  assert.equal(r.listening, 1);
});

test("no discord: recent speakers, newest first, no listening count", () => {
  const r = presenceFrom({ members: null, recent: [{ name: "A" }, { name: "B" }, { name: "A" }] });
  assert.deepEqual(r.people, [{ name: "A", speaking: false, avatar: null }, { name: "B", speaking: false, avatar: null }]);
  assert.equal(r.listening, null);
});

test("speakingName picks the one speaking member", () => {
  assert.equal(speakingName(members), "PabloGFX");
  assert.equal(speakingName([]), null);
  assert.equal(speakingName(null), null);
  assert.equal(speakingName([{ display: "a", speaking: true }, { display: "b", speaking: true }]), null);
});

test("discord members carry their avatar; recent speakers have none", () => {
  const r = presenceFrom({ members: [{ display: "A", avatar_url: "https://cdn.discordapp.com/a.png" }, { display: "B" }] });
  assert.deepEqual(r.people.map((p) => p.avatar), ["https://cdn.discordapp.com/a.png", null]);
  const n = presenceFrom({ members: null, recent: [{ name: "A" }] });
  assert.equal(n.people[0].avatar, null);
});

test("memberNamed finds the member behind a transcript name", () => {
  assert.equal(memberNamed(members, "PabloGFX").user_id, "2");
  assert.equal(memberNamed(members, "quiet1").user_id, "4");
  assert.equal(memberNamed(members, "pablogfx").user_id, "2");
  assert.equal(memberNamed(members, "Speaker 3"), null);
  assert.equal(memberNamed(null, "PabloGFX"), null);
  assert.equal(memberNamed(members, ""), null);
});

test("memberOf maps You to the signed-in member and others by name", () => {
  assert.equal(memberOf(members, "3", { isUser: true }).display, "n060dy");
  assert.equal(memberOf(members, null, { isUser: true }), null);
  assert.equal(memberOf(members, "3", { name: "PabloGFX", isUser: false }).user_id, "2");
  assert.equal(memberOf(null, "3", { isUser: true }), null);
});

test("talk hold rides over short gaps and lets go after the hold", () => {
  const hold = createTalkHold(800);
  const on = [{ user_id: "a", speaking: true }];
  const off = [{ user_id: "a", speaking: false }];
  assert.deepEqual([...hold.update(on, 0).talking], ["a"]);
  assert.equal(hold.update(on, 0).next, null);
  const gap = hold.update(off, 300);
  assert.deepEqual([...gap.talking], ["a"]);
  assert.equal(gap.next, 800);
  assert.deepEqual([...hold.update(off, 800).talking], []);
  assert.deepEqual([...hold.update(null, 900).talking], []);
});
