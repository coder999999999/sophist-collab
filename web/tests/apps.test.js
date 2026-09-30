import { test } from "node:test";
import assert from "node:assert/strict";
import { APP_PREFIX, appName, appOptions, parseCallAudio, resolveApp, sameExe } from "../static/js/logic/apps.js";

const APPS = { supported: true, apps: [
  { exe: "Discord.exe", name: "Discord", pid: 7, active: true },
  { exe: "chrome.exe", name: "chrome", pid: 9, active: false },
] };

test("first run picks Discord when it's there", () => {
  assert.equal(resolveApp({}, APPS), "Discord.exe");
  assert.equal(resolveApp({}, { supported: true, apps: [APPS.apps[1]] }), null);
});

test("a saved choice wins, including 'a device'", () => {
  assert.equal(resolveApp({ app: "chrome.exe" }, APPS), "chrome.exe");
  assert.equal(resolveApp({ app: null }, APPS), null);
});

test("no first-run default without a supported app list", () => {
  assert.equal(resolveApp({}, { supported: false, apps: [] }), null);
  assert.equal(resolveApp({}, null), null);
});

test("a saved app survives a failed or unsupported app list", () => {
  // The backend decides: it fails loudly if the app isn't running and
  // falls back with an error if Windows can't. Dropping the choice here
  // would silently capture everything.
  assert.equal(resolveApp({ app: "Discord.exe" }, { supported: false, apps: [] }), "Discord.exe");
  assert.equal(resolveApp({ app: "Discord.exe" }, null), "Discord.exe");
});

test("exe names match without case", () => {
  assert.ok(sameExe("discord.EXE", "Discord.exe"));
  assert.ok(!sameExe("Discord.exe", "chrome.exe"));
  assert.equal(appName("Discord.exe"), "Discord");
});

test("options mark what's playing and keep a missing saved app", () => {
  assert.deepEqual(appOptions(APPS, "Discord.exe"), [
    { value: `${APP_PREFIX}Discord.exe`, label: "Discord · playing" },
    { value: `${APP_PREFIX}chrome.exe`, label: "chrome" },
  ]);
  const opts = appOptions({ supported: true, apps: [] }, "discord.exe");
  assert.deepEqual(opts, [{ value: `${APP_PREFIX}discord.exe`, label: "discord (not running)" }]);
  assert.deepEqual(appOptions({ supported: false, apps: APPS.apps }, null), []);
  assert.deepEqual(appOptions({ supported: false, apps: [] }, "Discord.exe"), [
    { value: `${APP_PREFIX}Discord.exe`, label: "Discord (unavailable)" },
  ]);
});

test("select values parse back to prefs", () => {
  assert.deepEqual(parseCallAudio("app:Discord.exe"), { app: "Discord.exe" });
  assert.deepEqual(parseCallAudio(""), { app: null, loopback: null });
  assert.deepEqual(parseCallAudio("4"), { app: null, loopback: 4 });
});
