# Hangout View Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the web UI transcript-first: a short recap on top, a snappy live transcript laid out as a script, quiet inline callouts, presence, and Anthropic-brand light and dark themes.

**Architecture:** Vanilla ES modules in `web/static/js`, no bundler. Pure decision logic moves into small DOM-free modules under `web/static/js/logic/`, unit-tested with Node's built-in runner (`node --test`). DOM modules stay as they are (`h()` helpers, `store.on` events). One backend change adds `open_question` to `collab.topic`, and one makes Discord publish its state on speaking changes. Six stacked PRs on branches `pr8-tokens` … `pr13-presence`, each mergeable alone.

**Tech Stack:** HTML/CSS/vanilla JS (ES2022 modules); Node 24 `node:test` for logic tests; Python 3.11 + pytest (asyncio auto mode) for the backend; FastAPI serves `web/static`.

**Spec:** `docs/superpowers/specs/2026-09-29-hangout-view-design.md`. Mockup (direction D): https://claude.ai/artifact/PUQrkFi7dKWygoyQKdv4HH

## Global Constraints

- Windows-only project; target browsers are Edge and Chrome only. No platform detection, no macOS/Linux code.
- No network fonts: serif `Georgia, "Times New Roman", serif`; sans `"Segoe UI Variable Text", "Segoe UI", system-ui, sans-serif`. Delete the Google Fonts links.
- Colors only through the tokens in spec §8 (light and dark). Warm grays only.
- No uppercase or letter-spaced labels, no left-accent borders, no emoji, no mono outside the dev console.
- All text contrast ≥ 4.5:1 in both themes.
- Touch targets ≥ 40 px (≥ 44 px at ≤ 480 px wide).
- Quote, don't paraphrase: transcript text is shown exactly as received (no filler removal).
- Every change must work in `?demo=1` with no backend.
- Contract changes go into `docs/sidekick-contract.md` in the same commit.
- Never test with the GPU or a live call while the user is on a call.
- Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Bump the `?v=` cache-buster on `css/main.css` and `js/app.js` in `index.html` once per PR (`hang8` … `hang13`).

## Review Focus

1. **Reader scrolled up while live text keeps arriving** (partials, finals, callouts): the line they're reading must not move. This is pinned by the anchor-compensation check in Task 10.3 step 6.
2. **Reconnect rebuild** (demo "Join mid-call", or a WS blip): the "You joined" separator stays after the same line, no pending live turns are duplicated, and no partial is left stranded. Checked in Task 9.3 step 6 and Task 10.3 step 6.
3. **Speaker renamed or merged mid-call:** names update in the transcript, recap bullets, open question and presence avatars. Checked in Task 11.3 step 5 and Task 13.2 step 8.
4. **Very long unbroken text** (a URL in a line, a long open question) at 600 px wide: no horizontal page scroll. Pinned by `overflow-wrap: anywhere` in Task 9.2 and checked in Task 11.3 step 5.
5. **Older backend without `open_question`, or an empty `gist`:** the recap shows the topic only, with no empty "Still open" row. Pinned by the `recapModel` tests in Task 11.2.

## How to run things

- Logic tests: `node --test web/tests/` (from the repo root).
- Backend tests: `uv run pytest -q`.
- Demo UI: the preview config `ui-demo` (fixed in Task 8.1) serves `web/static` on port 8771. Open `http://localhost:8771/?demo=1&join=1` (mid-call) or `?demo=1` (fresh start; press Start). The demo strip has **Restart** and **Join mid-call**; Join mid-call exercises the reconnect path.

---

# PR 8 · Tokens, type, theme (`pr8-tokens`)

Restyle everything in place with the new palette, fonts and light/dark switch. No layout changes.

### Task 8.1: Tooling: demo server, logic test harness

**Files:**
- Modify: `.claude/launch.json` (the `ui-demo` entry)
- Create: `web/package.json`
- Create: `web/tests/smoke.test.js`

**Interfaces:**
- Produces: `node --test web/tests/` runs every `*.test.js` there; files under `web/` are ES modules.

- [ ] **Step 1: Point `ui-demo` at uv's Python** (`python` isn't on PATH on this machine). Replace the `ui-demo` entry:

```json
    {
      "name": "ui-demo",
      "runtimeExecutable": "uv",
      "runtimeArgs": ["run", "python", "-m", "http.server", "8771", "--directory", "web/static"],
      "port": 8771
    }
```

- [ ] **Step 2: Make `web/` an ES-module package for Node**

`web/package.json`:
```json
{ "private": true, "type": "module" }
```

- [ ] **Step 3: Write a smoke test**

`web/tests/smoke.test.js`:
```js
import { test } from "node:test";
import assert from "node:assert/strict";
import { MODE_LABEL } from "../static/js/modes.js";

test("logic modules import under node", () => {
  assert.equal(MODE_LABEL.casual, "casual");
});
```

- [ ] **Step 4: Run it.** `node --test web/tests/` should report 1 test passed.
- [ ] **Step 5: Start the demo.** Run preview_start `ui-demo` and open `/?demo=1&join=1`. The current UI loads with no console errors.
- [ ] **Step 6: Commit**

```bash
git switch -c pr8-tokens
git add .claude/launch.json web/package.json web/tests/smoke.test.js
git commit -m "tooling: demo server via uv, node test harness for UI logic"
```

### Task 8.2: Token block and component restyle

**Files:**
- Modify: `web/static/css/main.css:1-97` (tokens), plus the component rules listed below
- Modify: `web/static/index.html:9-12` (fonts, cache-buster, theme bootstrap)

**Interfaces:**
- Produces: CSS custom properties used by every later task: `--bg --surface --sunk --text --text-2 --text-3 --line --line-strong --hover --accent --accent-text --accent-hover --inverse --inverse-text --danger --ok --warn --focus --spk-0..5 --spk-0-tint..--spk-5-tint --spk-user --spk-user-tint --shadow --shadow-pop --backdrop --serif --sans --mono --gutter --column`. `<html data-theme="light|dark">` forces a theme; no attribute means follow the OS.

- [ ] **Step 1: Replace lines 1-97 of `main.css`** (the header comment, `:root`, the `body[data-mode]` rules and the light media block) with:

```css
/* Sophist — hangout view (docs/superpowers/specs/2026-09-29-hangout-view-design.md).
   Anthropic warm palette; light by default, dark via OS or data-theme. */

:root {
  color-scheme: light;
  --bg: #FAF9F5;
  --surface: #FFFFFF;
  --sunk: #F0EEE6;
  --text: #141413;
  --text-2: #3D3D3A;
  --text-3: #73726C;
  --line: rgba(31, 30, 29, 0.15);
  --line-strong: rgba(31, 30, 29, 0.30);
  --hover: rgba(115, 114, 108, 0.10);
  --accent: #D97757;
  --accent-text: #B85A3C;
  --accent-hover: #8F4129;
  --inverse: #141413;
  --inverse-text: #FAF9F5;
  --danger: #B3261E;
  --ok: #3F6B2F;
  --warn: #8A5A00;
  --focus: #D97757;
  --spk-0: #3A6A9C; --spk-0-tint: #DDE7F1;
  --spk-1: #A34E6D; --spk-1-tint: #F1DDE4;
  --spk-2: #5E7045; --spk-2-tint: #E2E8D8;
  --spk-3: #2E7676; --spk-3-tint: #D6EBEA;
  --spk-4: #6B4D9E; --spk-4-tint: #E6DFF2;
  --spk-5: #80651C; --spk-5-tint: #EFE6CC;
  --spk-user: var(--accent-text); --spk-user-tint: #F5E1D8;
  --shadow: 0 1px 3px rgba(20, 20, 19, 0.06);
  --shadow-pop: 0 12px 32px rgba(20, 20, 19, 0.14);
  --backdrop: rgba(20, 20, 19, 0.35);
  --serif: Georgia, "Times New Roman", serif;
  --sans: "Segoe UI Variable Text", "Segoe UI", system-ui, sans-serif;
  --mono: Consolas, ui-monospace, monospace;
  --gutter: 40px;
  --column: 820px;

  /* Legacy names, kept so untouched rules pick up the new palette. */
  --raised: var(--surface);
  --chip-open: var(--sunk);
  --user-bg: transparent;
  --border: var(--line);
  --border-strong: var(--line-strong);
  --dim: var(--text-3);
  --faint: var(--text-3);
  --accent-ink: var(--inverse-text);
  --accent-mode: var(--accent-text);
  --live: var(--accent);
}

@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    color-scheme: dark;
    --bg: #1F1E1D; --surface: #30302E; --sunk: #262624;
    --text: #F0EEE6; --text-2: #D1CFC5; --text-3: #9C9A92;
    --line: rgba(250, 249, 245, 0.10); --line-strong: rgba(250, 249, 245, 0.20);
    --hover: rgba(250, 249, 245, 0.06);
    --accent-text: #E08A6D; --accent-hover: #F0A68C;
    --inverse: #F0EEE6; --inverse-text: #141413;
    --danger: #F08B80; --ok: #A9BC8C; --warn: #D4B45E;
    --spk-0: #8DB4DB; --spk-0-tint: #2C3A48;
    --spk-1: #D98FA9; --spk-1-tint: #48303A;
    --spk-2: #A9BC8C; --spk-2-tint: #343B2B;
    --spk-3: #7CC4C4; --spk-3-tint: #233B3B;
    --spk-4: #B3A0D6; --spk-4-tint: #352C45;
    --spk-5: #D4B45E; --spk-5-tint: #403621;
    --spk-user-tint: #4A2E24;
    --shadow: 0 1px 3px rgba(0, 0, 0, 0.30);
    --shadow-pop: 0 12px 32px rgba(0, 0, 0, 0.45);
    --backdrop: rgba(0, 0, 0, 0.55);
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --bg: #1F1E1D; --surface: #30302E; --sunk: #262624;
  --text: #F0EEE6; --text-2: #D1CFC5; --text-3: #9C9A92;
  --line: rgba(250, 249, 245, 0.10); --line-strong: rgba(250, 249, 245, 0.20);
  --hover: rgba(250, 249, 245, 0.06);
  --accent-text: #E08A6D; --accent-hover: #F0A68C;
  --inverse: #F0EEE6; --inverse-text: #141413;
  --danger: #F08B80; --ok: #A9BC8C; --warn: #D4B45E;
  --spk-0: #8DB4DB; --spk-0-tint: #2C3A48;
  --spk-1: #D98FA9; --spk-1-tint: #48303A;
  --spk-2: #A9BC8C; --spk-2-tint: #343B2B;
  --spk-3: #7CC4C4; --spk-3-tint: #233B3B;
  --spk-4: #B3A0D6; --spk-4-tint: #352C45;
  --spk-5: #D4B45E; --spk-5-tint: #403621;
  --spk-user-tint: #4A2E24;
  --shadow: 0 1px 3px rgba(0, 0, 0, 0.30);
  --shadow-pop: 0 12px 32px rgba(0, 0, 0, 0.45);
  --backdrop: rgba(0, 0, 0, 0.55);
}
```

(The dark block appears twice on purpose: once for "follow the OS" and once for the manual override. CSS can't share a rule between a media query and a plain selector.)

- [ ] **Step 2: Restyle the components that break the constraints.** In `main.css`, change these rules to exactly:

```css
body { /* keep the other declarations */ font: 400 15px/1.5 var(--sans); }
.btn { border: 0.5px solid var(--line-strong); background: var(--surface); font-size: 14px; }
.btn-primary { background: var(--inverse); border-color: var(--inverse); color: var(--inverse-text); }
.btn-primary:hover:not(:disabled) { background: var(--text-2); border-color: var(--text-2); }
.demo-tag { padding: 1px 6px; border: 0.5px solid var(--line-strong); border-radius: 4px; color: var(--text-3); }
.demo-strip { font: 400 12px/1.3 var(--sans); }
.topbar { background: var(--bg); border-bottom: 0.5px solid var(--line); }
.meter, .live, .cloud-chip, .discord-chip { font-family: var(--sans); }
.headline { background: var(--bg); border-bottom: 0.5px solid var(--line); }
.hl-topic { font-family: var(--serif); font-weight: 500; letter-spacing: 0; }
.mode-chip { font: 500 12px var(--sans); letter-spacing: 0; text-transform: none; }
.pop-title { font: 600 14px var(--sans); letter-spacing: 0; text-transform: none; color: var(--text); }
.popover { background: var(--surface); border: 0.5px solid var(--line-strong); box-shadow: var(--shadow-pop); }
.divider-label { font: 400 12px var(--sans); letter-spacing: 0; text-transform: none; color: var(--text-3); }
.divider-time, .beat-time, .play-src, .play-meta, .play-link, .play-more, .pin-time, .pin-path,
.actionbar-note, .ledger-total, .ledger-lane, .ledger-recent, .set-status, .cloud-line, .lookup-kbd, .play-thread { font-family: var(--sans); }
.play-kind { font: 500 12px var(--sans); letter-spacing: 0; text-transform: none; color: var(--text-3); }
.verdict { font: 500 12px var(--sans); letter-spacing: 0; text-transform: none; }
.thread-title { font: 600 13px var(--sans); letter-spacing: 0; text-transform: none; color: var(--text-2); }
.beat-plays .play { background: var(--surface); border: 0.5px solid var(--line); }
.play.tap { background: var(--sunk); }
.drawer { background: var(--surface); border-left: 0.5px solid var(--line-strong); box-shadow: var(--shadow-pop); }
.toast { background: var(--surface); border: 0.5px solid var(--line-strong); box-shadow: var(--shadow-pop); }
.jump-live { border: 0; background: var(--inverse); color: var(--inverse-text); }
.jump-live:hover { background: var(--text-2); }
```

Then delete: `.beat-plays .play:has(.play-kind.emph) {…}`, `.headline::before {…}`, and the `border-left: 3px solid var(--accent);` declaration inside `.play.tap` (the rule above replaces it). Leave the dev console rules (lines 790+) on `var(--mono)`.

- [ ] **Step 3: Fonts, cache-buster, theme bootstrap in `index.html`.** Delete the three lines that start `<link rel="preconnect"` and `<link rel="stylesheet" href="https://fonts.googleapis.com`. Replace the stylesheet line and add a theme bootstrap right before it:

```html
  <script>try{var t=JSON.parse(localStorage.getItem("sophist:theme"));if(t==="light"||t==="dark")document.documentElement.dataset.theme=t;}catch(e){}</script>
  <link rel="stylesheet" href="css/main.css?v=hang8" />
```

Change the app script to `js/app.js?v=hang8`. Change `<meta name="color-scheme" content="dark light" />` to `content="light dark"`.

- [ ] **Step 4: Check both themes in the demo.** Open `/?demo=1&join=1`. With preview `resize_window` `colorScheme: "light"`, the background is ivory, text slate, and nothing uses a mono or uppercase label outside the dev console. Switch to `colorScheme: "dark"`: warm charcoal, light text. In each theme, run this in javascript_tool and confirm it prints nothing below 4.5:

```js
(() => { const lum = (c) => { const m = c.match(/\d+(\.\d+)?/g).map(Number).slice(0,3).map(v => { v/=255; return v<=0.03928? v/12.92 : ((v+0.055)/1.055)**2.4; }); return 0.2126*m[0]+0.7152*m[1]+0.0722*m[2]; };
  const bg = lum(getComputedStyle(document.body).backgroundColor); const out = [];
  for (const el of document.querySelectorAll(".name,.beat-text,.play-title,.play-kind,.hl-topic,.tk-text,.meter,.btn")) {
    const f = lum(getComputedStyle(el).color); const r = (Math.max(f,bg)+0.05)/(Math.min(f,bg)+0.05);
    if (r < 4.5) out.push([el.className, r.toFixed(2)]); } return out; })()
```

Fix any flagged rule by moving it to `--text-2` or `--text-3`.

- [ ] **Step 5: Commit**

```bash
git add web/static/css/main.css web/static/index.html
git commit -m "ui: anthropic warm palette, local fonts, light and dark tokens"
```

### Task 8.3: Appearance setting (System / Light / Dark)

**Files:**
- Create: `web/static/js/theme.js`
- Test: `web/tests/theme.test.js`
- Modify: `web/static/js/settings.js` (a new section after Chattiness)

**Interfaces:**
- Produces: `THEME_KEY = "sophist:theme"`; `normalizeTheme(v) → "system"|"light"|"dark"`; `applyTheme(v, root = document.documentElement)`, which sets or removes `root.dataset.theme`.

- [ ] **Step 1: Write the failing test**

`web/tests/theme.test.js`:
```js
import { test } from "node:test";
import assert from "node:assert/strict";
import { normalizeTheme, applyTheme } from "../static/js/theme.js";

test("normalizeTheme keeps known values and defaults to system", () => {
  assert.equal(normalizeTheme("dark"), "dark");
  assert.equal(normalizeTheme("light"), "light");
  assert.equal(normalizeTheme("system"), "system");
  assert.equal(normalizeTheme(null), "system");
  assert.equal(normalizeTheme("purple"), "system");
});

test("applyTheme sets or clears data-theme", () => {
  const root = { dataset: {} };
  applyTheme("dark", root);
  assert.equal(root.dataset.theme, "dark");
  applyTheme("system", root);
  assert.equal("theme" in root.dataset, false);
});
```

- [ ] **Step 2: Run it.** `node --test web/tests/theme.test.js` fails with "Cannot find module …/theme.js".

- [ ] **Step 3: Implement `theme.js`**

```js
// Appearance: follow the OS, or force light/dark. index.html applies the
// saved value before first paint; this module owns changes after that.

export const THEME_KEY = "sophist:theme";

export function normalizeTheme(v) {
  return v === "light" || v === "dark" ? v : "system";
}

export function applyTheme(v, root = globalThis.document?.documentElement) {
  if (!root) return;
  const t = normalizeTheme(v);
  if (t === "system") delete root.dataset.theme;
  else root.dataset.theme = t;
}
```

- [ ] **Step 4: Run it.** `node --test web/tests/` passes.

- [ ] **Step 5: Add the setting.** In `settings.js`, add `import { THEME_KEY, applyTheme, normalizeTheme } from "./theme.js";` and `storageGet, storageSet` to the `./dom.js` import. In `build()`, after the chattiness `seg` is built, add:

```js
    const themeSeg = h("div", { class: "segmented", role: "radiogroup", "aria-labelledby": "set-theme-label" });
    el.theme = {};
    for (const [v, label] of [["system", "System"], ["light", "Light"], ["dark", "Dark"]]) {
      const input = h("input", { type: "radio", name: "theme", value: v, id: `theme-${v}` });
      input.addEventListener("change", () => {
        storageSet(THEME_KEY, v);
        applyTheme(v);
      });
      el.theme[v] = input;
      themeSeg.append(input, h("label", { for: `theme-${v}`, text: label }));
    }
```

Insert this section after the Chattiness section in `pop.replaceChildren(...)`:

```js
      h("section", { class: "set-sec" },
        h("span", { class: "set-label", id: "set-theme-label", text: "Appearance" }),
        themeSeg),
```

In `fillGoal()`, add: `el.theme[normalizeTheme(storageGet(THEME_KEY))].checked = true;`

- [ ] **Step 6: Check it in the demo.** Settings → Appearance → Dark switches instantly. Reload and it stays dark. System follows `resize_window colorScheme`.
- [ ] **Step 7: Commit**

```bash
git add web/static/js/theme.js web/tests/theme.test.js web/static/js/settings.js
git commit -m "settings: appearance (system, light, dark)"
```

---

# PR 9 · Transcript first (`pr9-transcript`, stacked on pr8)

Delete the Cards view, lay out the transcript as a script, add backchannels and the "You joined" separator, simplify the top bar, and add the composer.

### Task 9.1: Backchannel detection (logic)

**Files:**
- Create: `web/static/js/logic/transcript.js`
- Test: `web/tests/transcript.test.js`

**Interfaces:**
- Produces: `isBackchannel(text: string) → boolean`; `SETTLE_AFTER = 30`.

- [ ] **Step 1: Write the failing test**

`web/tests/transcript.test.js`:
```js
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
```

- [ ] **Step 2: Run it.** `node --test web/tests/transcript.test.js` fails (module missing).

- [ ] **Step 3: Implement**

`web/static/js/logic/transcript.js`:
```js
// Transcript decisions with no DOM: backchannels, when a beat settles, and
// where a live partial goes. Unit-tested under node (web/tests).

export const SETTLE_AFTER = 30;

// Yes/no stay out: as an answer they carry meaning.
const FILLER = new Set([
  "mm", "mmm", "mhm", "mmhm", "mm-hmm", "mhmm", "uh-huh", "uh", "huh", "hm", "hmm",
  "yeah", "yep", "yup", "right", "ok", "okay", "sure", "cool", "nice", "wow",
  "oh", "ah", "so", "true", "exactly", "lol", "haha",
]);

export function isBackchannel(text) {
  const words = String(text || "").toLowerCase().replace(/[^\p{L}\p{N}\s'-]/gu, " ").split(/\s+/).filter(Boolean);
  return words.length > 0 && words.length <= 3 && words.every((w) => FILLER.has(w));
}
```

- [ ] **Step 4: Run it.** `node --test web/tests/` passes. (`"mm mm mm mm"` is 4 words, so false.)
- [ ] **Step 5: Commit**

```bash
git switch -c pr9-transcript
git add web/static/js/logic/transcript.js web/tests/transcript.test.js
git commit -m "ui: backchannel detection for compact transcript lines"
```

### Task 9.2: Remove the Cards view and add the composer

**Files:**
- Modify: `web/static/index.html` (the `#stream` section, footer, top bar, hints)
- Modify: `web/static/js/app.js` (view logic, toolbar, keyboard)
- Modify: `web/static/js/plays.js` (the stream half), `web/static/js/actions.js` (`streamActs`), `web/static/js/catchup.js`, `web/static/js/tray.js`, `web/static/js/drawer.js`, `web/static/js/beats.js:43`, `web/static/js/topbar.js`, `web/static/js/dev-console.js`, `web/static/js/settings.js`
- Modify: `web/static/css/main.css`

**Interfaces:**
- Consumes: tokens from 8.2.
- Produces: `ctx.tray.open()`; `toggleDevConsole()` exported from `dev-console.js`; composer ids `tb-lookup` (form), `tb-lookup-input`, `tb-catchup`, `tb-respond` (ids unchanged). `ctx.isTranscript` and `ctx.setTranscript` no longer exist.

- [ ] **Step 1: HTML.** In `index.html`:
  - Delete `<section id="stream" …>…</section>` (lines 104-114), `<p id="stream-hint" …>`, `#pins-btn`, the `.view-switch` div, `#devconsole-pill`, the `.toolbar-spacer` span and `<span class="brand">…</span>`.
  - Replace `<p id="beat-hint"…>` text with `Press Enter for actions: look up, fact-check, help me respond, explain, pin. Shortcuts: slash focuses the box, c catches you up, r helps you chime in.`
  - Replace the whole `<footer class="footer">…</footer>` with:

```html
  <footer class="footer">
    <form id="tb-lookup" class="composer" role="search">
      <label class="sr-only" for="tb-lookup-input">Look something up, or ask about the conversation</label>
      <input id="tb-lookup-input" type="text" placeholder="Look something up, or ask about the conversation" autocomplete="off" maxlength="120" enterkeyhint="search" aria-keyshortcuts="/" />
      <button id="tb-catchup" class="btn btn-sunk" type="button" title="Catch me up (c)" aria-keyshortcuts="c" aria-expanded="false" aria-controls="catchup">Catch me up<span id="tb-catchup-dot" class="badge-dot" hidden></span></button>
      <button id="tb-respond" class="btn btn-primary" type="button" title="Help me chime in (r)" aria-keyshortcuts="r">Help me chime in</button>
    </form>
  </footer>
```

  - In the top bar, before the settings button, add the wordmark: `<span class="wordmark" aria-hidden="true">Sophist</span>`. Delete `<span id="live" …>…</span>`.
  - Replace `<button id="start-btn" …>Start</button>` with `<button id="start-btn" class="btn start-btn" type="button"><span class="live-dot" aria-hidden="true"></span><span id="start-label">Start</span></button>`.

- [ ] **Step 2: `app.js`.**
  - Delete `TRANSCRIPT_KEY`, `initView` and its call.
  - In `initToolbar`, delete the `tb-transcript` and `tb-plays` listeners, the `if (!ctx.isTranscript()) $("scroller").scrollTop = 0;` line and `ctx.syncTranscriptBtn();`. Change the respond title to `` u ? `Help me chime in on ${store.speakerName(u)} (r)` : "Nobody else has spoken yet" ``.
  - In `initKeyboard`: in `moveCard`, change the selector to `"#spine .play-row"`. Delete both `if (ctx.isTranscript()) return;` lines and the `case "t":` block.
  - Change `ctx.plays = initPlays(ctx)` to stay as is, and `initTray(ctx)` to `ctx.tray = initTray(ctx);`.
  - Update the header comment: `// Recap + live transcript with inline callouts (docs/superpowers/specs/2026-09-29-hangout-view-design.md).`

- [ ] **Step 3: `plays.js`.** Delete `STREAM_COUNT`, `streamViews`, `streamHost`, `renderStream` and every call to it, and `renderStream` in the returned object. Change `dismiss` so it only calls `renderBeat(beatId)` in both branches. In the `store.on("play", …)` handler, replace the block from `if (!ctx.isTranscript()) {` through `return;\n    }` with nothing, so the handler ends with:

```js
    if (!isNew) return;
    announce(play);
    if (stick) conv.scrollToBottom();
    else if (play.origin === "tap") mainViews.get(play.id)?.root.scrollIntoView({ block: "nearest", behavior: "smooth" });
```

  In the reset handler, delete `streamHost.replaceChildren(); renderStream();`.

- [ ] **Step 4: `actions.js`.** Delete `const streamActs = $("stream-acts");`, the three lines in `makeLine` that build `b` and append it to `streamActs`, and `streamActs.replaceChildren();` in reset.

- [ ] **Step 5: `catchup.js`.** In the `catchup-full` click handler, replace `if (ctx.isTranscript()) conv.jumpToLive();` with `conv.jumpToLive();`. In `renderJump`, change `show` to `!conv.isAtBottom()`. Delete `store.on("view", renderJump);`.

- [ ] **Step 6: `beats.js`.** Delete line 43 (`if (!document.body.classList.contains("show-transcript")) return;`).

- [ ] **Step 7: `tray.js`.** Delete the `btn` and `count` constants, `renderCount` and its calls, and the `btn.addEventListener("click", …)` block. Delete `if (!ctx.isTranscript()) ctx.setTranscript(true);` in `reveal`. Add before `store.on("pins", …)`:

```js
  function open() {
    render();
    dlg.showModal();
  }
```

  Change `store.on("pins", …)` to `store.on("pins", () => { if (dlg.open) render(); });` and end the function with `return { open };`.

- [ ] **Step 8: `drawer.js`.** Delete `if (!ctx.isTranscript()) ctx.setTranscript(true);` in `quoteBlock`.

- [ ] **Step 9: `dev-console.js`.** Make the pill optional and export a toggle:
  - In `open`/`close`, change `pill.classList…` to `pill?.classList…`.
  - In `initDevConsole`, change the guard to `if (!panel) { console.warn("Dev console DOM not found"); return; }` and `pill.addEventListener` to `pill?.addEventListener`.
  - Add `export function toggleDevConsole() { toggle(); }`.

- [ ] **Step 10: `settings.js` footer.** Import `toggleDevConsole` from `./dev-console.js?v=9` (the same specifier `app.js` uses, so it's one module instance). Replace the `pop-foot` paragraph in `build()` with:

```js
      h("div", { class: "pop-foot set-foot" },
        h("button", { class: "btn btn-quiet", type: "button", onClick: () => { togglePopover(pop, gear); ctx.tray.open(); } }, "Pinned"),
        h("button", { class: "btn btn-quiet", type: "button", onClick: () => { togglePopover(pop, gear); toggleDevConsole(); } }, "Dev console"),
        h("a", { href: "stack.html", target: "_blank", rel: "noopener" }, "What's in the box")),
```

- [ ] **Step 11: `topbar.js`.** Delete `live` and `liveLabel`, `renderClock` and its `setInterval`. Replace `renderLive` with:

```js
  function renderLive() {
    const reconnecting = store.connection === "closed";
    const busy = ctx.capture?.isBusy?.() || false;
    $("start-label").textContent = reconnecting ? "Reconnecting…" : store.isListening ? "Stop" : "Start";
    startBtn.classList.toggle("is-live", store.isListening && !reconnecting);
    startBtn.disabled = busy || reconnecting;
    startBtn.setAttribute("aria-label", reconnecting ? "Reconnecting to Sophist" : store.isListening ? "Stop listening" : "Start listening");
    document.body.classList.toggle("is-live", store.isListening);
  }
```

- [ ] **Step 12: CSS.** Delete these rule groups from `main.css`: `.brand`, `.live*`, `#live-label*`, `.view-switch*`, everything under `/* ── Stream (default view) */` (`.stream`, `.stream-list*`, `.stream-acts`, `.stream-empty`, `.ghost-card*`, `.ghost-line`, `.firstrun:not([hidden]) ~ .stream …`), `body:not(.show-transcript) …` and `body.show-transcript …`, `.toolbar*`, `.lookup*`, and the phone overrides that name them (`.toolbar …`, `.lookup …`, `#pins-btn`, `.view-switch …`, `.live …`, `.brand …`). Add:

```css
.wordmark { font: 500 19px/1 var(--serif); color: var(--text); margin-right: 4px; }
.start-btn { gap: 8px; min-width: 76px; }
.start-btn .live-dot { display: none; width: 7px; height: 7px; border-radius: 50%; background: var(--accent); }
.start-btn.is-live .live-dot { display: inline-block; animation: pulse 1.6s ease-in-out infinite; }

.footer { flex-shrink: 0; background: var(--bg); padding: 12px var(--gutter) calc(20px + env(safe-area-inset-bottom)); }
.composer {
  display: flex; align-items: center; gap: 8px; max-width: var(--column); margin: 0 auto;
  padding: 6px 6px 6px 16px; border-radius: 16px;
  background: var(--surface); border: 0.5px solid var(--line-strong); box-shadow: var(--shadow);
}
.composer input { flex: 1 1 auto; min-width: 0; height: 44px; border: 0; outline: none; background: transparent; color: var(--text); font-size: 16px; }
.composer input::placeholder { color: var(--text-3); }
.composer:focus-within { border-color: var(--accent); }
.composer .btn { height: 40px; border-radius: 10px; border: 0; }
.btn-sunk { background: var(--sunk); color: var(--text); }
.btn-sunk:hover:not(:disabled) { background: var(--hover); }
.set-foot { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 8px; }
.beat-text, .play-title, .hl-topic, .pin-body, .thread-a { overflow-wrap: anywhere; }

@media (max-width: 600px) {
  :root { --gutter: 16px; }
  .composer { flex-wrap: wrap; padding: 8px; }
  .composer input { flex: 1 1 100%; padding: 0 8px; }
  .composer .btn { flex: 1 1 40%; height: 44px; }
}
```

- [ ] **Step 13: Check it.** `grep -rn "show-transcript\|isTranscript\|setTranscript\|stream-list\|pins-btn" web/static` prints nothing. In the demo (`?demo=1&join=1`):
  - The transcript shows by default, and there's no Cards/Transcript switch.
  - The composer's input submits a look-up, and Catch me up and Help me chime in work.
  - Settings → Pinned opens the tray, and Settings → Dev console opens the console; Ctrl+` still works.
  - Stop shows a pulsing clay dot while listening.
  - The console has no errors.
  - At 375 px wide (`resize_window mobile`) there's no horizontal scroll.
- [ ] **Step 14: Commit**

```bash
git add -A web/static
git commit -m "ui: transcript is the only view; composer replaces the tool bar"
```

### Task 9.3: Script layout, backchannels, separators, "You joined"

**Files:**
- Modify: `web/static/js/store.js` (`joinedAfter`, beat sealing after the join point)
- Modify: `web/static/js/beats.js` (`buildBeat`, `refreshHead`, `renderAll`, `buildDivider`, utterance handler)
- Modify: `web/static/css/main.css` (beat, separator rules)

**Interfaces:**
- Consumes: `isBackchannel`, `SETTLE_AFTER` (9.1).
- Produces: `store.joinedAfter: {uttId: string, ts: string} | null`. Beat DOM: `article.beat[data-beat-id][data-spk]` > `div.beat-who` (`.name`, `time.beat-time`, `.beat-status`) + `div.beat-body` (`.sr-only`, `p.beat-text`, `.beat-plays`, `.beat-work`). Classes: `cont` (same speaker continues), `bc` (backchannel), `user`, `settled`. Separator: `div.sep[role=separator] > span.sep-text`. `parts.get(id)` keeps its keys `{el, head, name, sr, time, text, plays, work}` (`head` is now the `.beat-who` element).

- [ ] **Step 1: Store: remember where the viewer came in.** In `store.js`, add `joinedAfter: null,` under `loadedMidSession`. In `reset(snap)`, delete the existing `if (snap.initial) store.loadedMidSession = …;` line. Put this block right after the `store.topic = …` lines, **above** the utterance loop, so `addUtterance` sees `joinedAfter` while rebuilding:

```js
      if (snap.initial) {
        store.loadedMidSession = !!snap.capture && snap.capture.state === "listening" && utts.length > 0;
        store.joinedAfter = store.loadedMidSession
          ? { uttId: utts[utts.length - 1].id, ts: new Date().toISOString() }
          : null;
      }
```

  Then, right after `while (pi < plays.length) addPlay(plays[pi++]);`, drop a join point from another session:

```js
      if (store.joinedAfter && !store.uttById.has(store.joinedAfter.uttId)) store.joinedAfter = null;
```

  Then change the continue-beat condition in `addUtterance` to:

```js
    const lastUttId = last ? last.uttIds[last.uttIds.length - 1] : null;
    if (last && last.speaker === key && !last.sealed && last.words < PARAGRAPH_WORDS
        && !store.breaks.has(u.id) && lastUttId !== store.joinedAfter?.uttId) {
```

  In `startNewSession(key)`, add `store.joinedAfter = null;` before `setSession(key)`.

- [ ] **Step 2: `beats.js`: imports and beat builder.** Add `import { isBackchannel, SETTLE_AFTER } from "./logic/transcript.js";`. Add `const beatEls = [];` next to `parts`. Replace `buildBeat` with:

```js
  function uttSpan(u) {
    return h("span", { class: "utt", dataset: { uid: u.id }, title: fmtClock(u.timestamp, true), text: u.text });
  }

  function appendUtt(p, u) {
    if (!u) return;
    if (p.text.childNodes.length) p.text.append(" ");
    p.text.append(uttSpan(u));
  }

  function markBackchannel(beat, p) {
    const only = beat.uttIds.length === 1 ? store.uttById.get(beat.uttIds[0]) : null;
    p.el.classList.toggle("bc", !!only && isBackchannel(only.text));
  }

  function buildBeat(beat) {
    const first = store.uttById.get(beat.uttIds[0]);
    const name = store.speakerName(first);
    const el = h("article", { class: beat.isUser ? "beat user" : "beat", dataset: { beatId: beat.id, spk: beat.speaker } });
    el.style.setProperty("--spk", store.speakerColor(beat.label, beat.isUser));
    const nameEl = h("span", { class: "name", text: name });
    const time = h("time", { class: "beat-time", datetime: first?.timestamp || "", text: fmtClock(first?.timestamp) });
    const who = h("div", { class: "beat-who", "aria-hidden": "true" }, nameEl, time, h("span", { class: "beat-status", text: "talking" }));
    const sr = h("span", { class: "sr-only", text: `${name}: ` });
    const text = h("p", { class: "beat-text", tabindex: "0", "aria-describedby": "beat-hint" });
    const plays = h("div", { class: "beat-plays" });
    const work = h("div", { class: "beat-work" });
    el.append(who, h("div", { class: "beat-body" }, sr, text, plays, work));
    const p = { el, head: who, name: nameEl, sr, time, text, plays, work };
    parts.set(beat.id, p);
    for (const id of beat.uttIds) appendUtt(p, store.uttById.get(id));
    markBackchannel(beat, p);
    return p;
  }

  function trackBeat(el) {
    beatEls.push(el);
    if (beatEls.length > SETTLE_AFTER) beatEls[beatEls.length - 1 - SETTLE_AFTER].classList.add("settled");
  }
```

  Delete the old `appendUtt`.

- [ ] **Step 3: Separators and heads.**

```js
  function buildSep(text, extra = {}) {
    return h("div", { class: "sep", role: "separator", ...extra }, h("span", { class: "sep-text", text }));
  }

  function buildDivider(t) {
    return buildSep(`${t.topic} · ${fmtClock(t.ts)}`, { "aria-label": `New topic: ${t.topic}`, dataset: { anchor: t.anchor_utterance_id } });
  }

  function buildJoined(j) {
    return buildSep(`You joined at ${fmtClock(j.ts)}`, { dataset: { joined: "1" } });
  }

  function refreshHead(beatId) {
    const p = parts.get(beatId);
    const beat = store.beatById.get(beatId);
    if (!p || !beat) return;
    const prev = p.el.previousElementSibling;
    p.el.classList.toggle("cont", !!prev && prev.classList.contains("beat") && prev.dataset.spk === beat.speaker);
  }
```

- [ ] **Step 4: `renderAll` and the live handlers.** Replace `renderAll` with:

```js
  function renderAll() {
    parts.clear();
    dividers.clear();
    beatEls.length = 0;
    const frag = document.createDocumentFragment();
    let prevKey = null;
    const joined = store.joinedAfter;
    for (const beat of store.beats) {
      const p = buildBeat(beat);
      const brk = store.breaks.get(beat.uttIds[0]);
      if (brk) {
        const d = buildDivider(brk);
        dividers.set(beat.uttIds[0], d);
        frag.append(d);
        prevKey = null;
      }
      p.el.classList.toggle("cont", prevKey === beat.speaker);
      prevKey = beat.speaker;
      frag.append(p.el);
      beatEls.push(p.el);
      if (joined && beat.uttIds.includes(joined.uttId)) {
        frag.append(buildJoined(joined));
        prevKey = null;
      }
    }
    for (const el of beatEls.slice(0, -SETTLE_AFTER)) el.classList.add("settled");
    spine.replaceChildren(frag);
    setAtBottom(true);
    scrollToBottom();
  }
```

  In `store.on("utterance", …)`: after `spine.append(p.el);` add `trackBeat(p.el);`. In the else branch, after `appendUtt(parts.get(beat.id), utt);`, add `markBackchannel(beat, parts.get(beat.id));`. In `store.on("split", …)`, after `src.el.after(p.el);`, add `trackBeat(p.el); markBackchannel(from, src);`.

- [ ] **Step 5: CSS.** Replace the `.divider*` and `.beat*` rules (`.beat` through `.beat-text ::selection`, including the `.dot` and `.name` rules) with:

```css
.column { max-width: var(--column); margin: 0 auto; padding: 0 var(--gutter) 24px; }
.spine { display: flex; flex-direction: column; gap: 20px; padding-top: 16px; }

.sep { display: flex; align-items: center; gap: 12px; font-size: 12px; color: var(--text-3); }
.sep::before, .sep::after { content: ""; flex: 1 1 24px; height: 0.5px; background: var(--line); }
.sep-text { max-width: 70%; text-align: center; }

.beat { display: grid; grid-template-columns: 96px minmax(0, 1fr); column-gap: 20px; position: relative; }
.beat.settled { content-visibility: auto; contain-intrinsic-size: auto 72px; }
.beat-who { display: flex; flex-direction: column; align-items: flex-end; gap: 2px; padding-top: 3px; text-align: right; min-width: 0; }
.name { max-width: 100%; font-size: 14px; font-weight: 600; color: var(--spk, var(--text-2)); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.beat-time { font-size: 12px; color: var(--text-3); }
.beat-status { display: none; align-items: center; gap: 6px; font-size: 12px; color: var(--accent-text); }
.beat-status::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: var(--accent); animation: pulse 1.6s ease-in-out infinite; }
.beat.talking .beat-status { display: inline-flex; }
.beat.talking .beat-time { display: none; }
.beat.cont { margin-top: -8px; }
.beat.cont .beat-who { visibility: hidden; }
.beat-body { min-width: 0; }
.beat-text { margin: 0; font-size: 16px; line-height: 1.6; color: var(--text); cursor: pointer; border-radius: 4px; }
.beat-text:focus-visible { outline-offset: 4px; }
.beat.user .name { color: var(--spk-user); }
.beat.selected .beat-text { background: var(--hover); box-shadow: 0 0 0 6px var(--hover); }
.beat.bc { margin-top: -10px; }
.beat.bc .name { font-size: 13px; font-weight: 500; }
.beat.bc .beat-time { display: none; }
.beat.bc .beat-text { font-size: 14px; line-height: 1.5; color: var(--text-3); }
.utt { border-radius: 3px; }
.utt.flash, .flash { animation: flash 1.6s ease; }
@keyframes flash { 0%, 30% { background: color-mix(in srgb, var(--accent) 24%, transparent); } 100% { background: transparent; } }
.beat-text ::selection { background: color-mix(in srgb, var(--accent) 32%, transparent); }

@media (max-width: 600px) {
  .beat { grid-template-columns: minmax(0, 1fr); }
  .beat-who { flex-direction: row; align-items: baseline; justify-content: flex-start; gap: 8px; padding: 0 0 2px; text-align: left; }
  .beat.cont .beat-who { display: none; }
}
```

  In the ≤ 480 px block, delete `.beat { padding… }`, `.beat-text { font-size: 15px; }` and `.beat-time { display: none; }`.

- [ ] **Step 6: Check it in the demo.** On `/?demo=1&join=1`:
  - Names sit in a right-aligned column in each speaker's color, with HH:MM under them.
  - Consecutive turns hide the name.
  - The one-word "yeah" style lines render small and gray.
  - A "You joined at …" separator sits after the last pre-join line, and the next line starts a new paragraph below it.
  - Click **Join mid-call** twice: there's exactly one separator each time, in the right place.
  - Wait for a topic change: it shows as a centered separator with the time.
  - Selecting a line still shows the action bar.
- [ ] **Step 7: Commit**

```bash
git add web/static/js/store.js web/static/js/beats.js web/static/css/main.css
git commit -m "ui: script-style transcript, backchannels, you-joined separator"
```

---

# PR 10 · Snappy live line (`pr10-live`, stacked on pr9)

### Task 10.1: Spike: column-reverse scroller in Edge and Chrome (30 min, throwaway)

**Files:**
- Create (throwaway, not committed): `web/static/spike-scroll.html`

- [ ] **Step 1: Write the spike page**

```html
<!doctype html><meta charset="utf-8"><title>scroll spike</title>
<style>
  body{margin:0;height:100vh;display:flex;flex-direction:column;font:16px/1.6 system-ui}
  #s{flex:1;overflow-y:auto;display:flex;flex-direction:column-reverse;overflow-anchor:none}
  #c{margin-bottom:auto;padding:0 20px 200px}
  p{margin:0 0 12px}
</style>
<div id="s"><div id="c"></div></div>
<script>
const s = document.getElementById("s"), c = document.getElementById("c");
let n = 0;
function hold(fn){ const r=s.getBoundingClientRect(); const a=document.elementFromPoint(r.left+r.width/2,r.top+12)?.closest("p");
  const atEnd=Math.abs(s.scrollTop)<80; const before=a?a.getBoundingClientRect().top:0; fn();
  if(!atEnd&&a){ const d=a.getBoundingClientRect().top-before; if(Math.abs(d)>0.5) s.scrollTop+=d; } }
setInterval(()=>hold(()=>{ const p=document.createElement("p"); p.textContent=`line ${++n} `+"words ".repeat(5+n%20); c.append(p); }),150);
setInterval(()=>hold(()=>{ const last=c.lastElementChild; if(last) last.textContent+=" more"; }),50);
</script>
```

- [ ] **Step 2: Measure in Edge and Chrome.** Open `http://localhost:8771/spike-scroll.html` in the preview, and also in Edge and Chrome on this PC. Confirm:
  - (a) Left alone, the newest line stays visible with no JS pinning, and `s.scrollTop` stays 0.
  - (b) After scrolling up with the wheel, the line at the top of the view doesn't move while lines keep arriving. Check by reading `document.elementFromPoint` before and after 5 s in javascript_tool.
  - (c) With few lines, content starts at the top, not at the bottom.
  - (d) The Performance panel over 10 s shows no frame over 16 ms.
- [ ] **Step 3: Decide.** If (a) to (c) all hold, use **REVERSED** mode (Task 10.3 as written). If any fail, use **NORMAL** mode:
  - In Task 10.3, set `const REVERSED = false;`.
  - Drop `flex-direction: column-reverse` and `margin-bottom: auto` from the CSS.
  - The code already branches on `REVERSED`.
- [ ] **Step 4: Record the result.** Write two lines in the PR description: the mode chosen, and the measured worst frame. Delete `spike-scroll.html`. Nothing to commit.

### Task 10.2: Partial placement (logic)

**Files:**
- Modify: `web/static/js/logic/transcript.js`
- Test: `web/tests/transcript.test.js`

**Interfaces:**
- Produces: `PARTIAL_JOIN_MS = 20000`; `partialPlacement({ stream, isUser, speaking, last, now }) → "append" | "pending"`, where `last` is `null` or `{ source, isUser, closed, lastTs, name }`. `speaking` is the Discord speaking name or `null`.

- [ ] **Step 1: Write the failing tests** (append to `web/tests/transcript.test.js`):

```js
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
```

- [ ] **Step 2: Run it.** `node --test web/tests/transcript.test.js` fails: `partialPlacement` is not exported.

- [ ] **Step 3: Implement** (append to `logic/transcript.js`):

```js
export const PARTIAL_JOIN_MS = 20000;

export function partialPlacement({ stream, isUser, speaking, last, now }) {
  if (!last || last.closed) return "pending";
  if (last.source !== stream || last.isUser !== !!isUser) return "pending";
  if (!Number.isFinite(last.lastTs) || now - last.lastTs > PARTIAL_JOIN_MS) return "pending";
  if (speaking && speaking !== last.name) return "pending";
  return "append";
}
```

- [ ] **Step 4: Run it.** `node --test web/tests/` passes.
- [ ] **Step 5: Commit**

```bash
git switch -c pr10-live
git add web/static/js/logic/transcript.js web/tests/transcript.test.js
git commit -m "ui: decide where a live partial goes"
```

### Task 10.3: One writer, anchored scrolling, partials in the beat

**Files:**
- Modify: `web/static/js/store.js` (`beat.source`)
- Replace: `web/static/js/beats.js` (full file below)
- Delete: `web/static/js/partials.js`
- Modify: `web/static/js/app.js` (route partials), `web/static/js/plays.js` (the play handler), `web/static/css/main.css` (scroller, partial)

**Interfaces:**
- Consumes: `partialPlacement`, `isBackchannel`, `SETTLE_AFTER`; `store.joinedAfter`; optional `ctx.speakingName?: () => string | null` (set in PR 13).
- Produces on `ctx.conv`: `getParts(beatId)`, `isAtBottom()`, `shouldStick()`, `onBottomChange(fn)`, `schedule(fn)` (batched per frame, keeps the reader's line still), `mutate(fn)` (the same, run now), `keepBottom(fn)` (alias of `mutate`), `scrollToBottom()` (pins only if at the end), `jumpToLive()`, `flash(el)`, `partial(data)` (a `transcript.partial` payload).

- [ ] **Step 1: Store: remember each beat's stream.** In `addUtterance`, add `source: u.source || "loopback",` to the new beat object. In `splitBeatAt`, add `source: beat.source,` to `next`.

- [ ] **Step 2: Replace `beats.js`** with the complete file below. It keeps Task 9.3's builders and adds the batcher, anchoring and partials.

```js
// Conversation spine: beats (one speaker turn), live partials, separators.
// One writer: every DOM change goes through apply(), which keeps the line
// the reader is looking at still, batches live updates per frame, and lets
// the column-reverse scroller hold the live end without JS pinning.

import { $, h, fmtClock, tsMs } from "./dom.js";
import { isBackchannel, partialPlacement, SETTLE_AFTER } from "./logic/transcript.js";

const END_SLOP = 80;
const REVERSED = true; // Task 10.1 spike result; false = normal-direction fallback

export function initConversation(ctx) {
  const { store, transport } = ctx;
  const scroller = $("scroller");
  const spine = $("spine");
  const parts = new Map();
  const dividers = new Map();
  const partials = new Map(); // stream → { beatId, gap, span, textEl, pendingEl }
  const beatEls = [];
  const bottomListeners = [];
  let atEnd = true;
  let queue = [];
  let raf = 0;
  let intentUntil = 0;

  const intent = (ms) => () => { intentUntil = Math.max(intentUntil, performance.now() + ms); };
  scroller.addEventListener("wheel", intent(500), { passive: true });
  scroller.addEventListener("touchmove", intent(1500), { passive: true });
  scroller.addEventListener("touchend", intent(1500), { passive: true });
  scroller.addEventListener("keydown", intent(800));
  scroller.addEventListener("pointerdown", () => { intentUntil = Infinity; });
  window.addEventListener("pointerup", () => { if (intentUntil === Infinity) intentUntil = performance.now() + 500; });

  const distanceFromEnd = () => (REVERSED
    ? Math.abs(scroller.scrollTop)
    : scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight);
  const pinEnd = () => { scroller.scrollTop = REVERSED ? 0 : scroller.scrollHeight; };

  function setAtEnd(value) {
    if (value === atEnd) return;
    atEnd = value;
    for (const fn of bottomListeners) fn(atEnd);
  }

  scroller.addEventListener("scroll", () => {
    const gap = distanceFromEnd();
    if (gap < END_SLOP) setAtEnd(true);
    else if (performance.now() < intentUntil || gap > scroller.clientHeight) setAtEnd(false);
  }, { passive: true });

  // ── The one writer ──────────────────────────────────────────────────────

  function anchorEl() {
    const r = scroller.getBoundingClientRect();
    const hit = document.elementFromPoint(r.left + r.width / 2, r.top + 12);
    return hit && scroller.contains(hit) ? hit.closest(".beat, .sep") : null;
  }

  function apply(fns) {
    const hold = atEnd ? null : anchorEl();
    const before = hold ? hold.getBoundingClientRect().top : 0;
    for (const fn of fns) {
      try { fn(); } catch (e) { console.error("[beats] update failed", e); }
    }
    if (hold && hold.isConnected) {
      const delta = hold.getBoundingClientRect().top - before;
      if (Math.abs(delta) > 0.5) scroller.scrollTop += delta;
    } else if (atEnd) {
      pinEnd();
    }
  }

  function flush() {
    raf = 0;
    const fns = queue;
    queue = [];
    apply(fns);
  }

  function schedule(fn) {
    queue.push(fn);
    if (!raf) raf = requestAnimationFrame(flush);
  }

  function mutate(fn) {
    apply([fn]);
  }

  // ── Builders ────────────────────────────────────────────────────────────

  function uttSpan(u) {
    return h("span", { class: "utt", dataset: { uid: u.id }, title: fmtClock(u.timestamp, true), text: u.text });
  }

  function appendUtt(p, u) {
    if (!u) return;
    if (p.text.childNodes.length) p.text.append(" ");
    p.text.append(uttSpan(u));
  }

  function markBackchannel(beat, p) {
    const only = beat.uttIds.length === 1 ? store.uttById.get(beat.uttIds[0]) : null;
    p.el.classList.toggle("bc", !!only && isBackchannel(only.text));
  }

  function buildBeat(beat) {
    const first = store.uttById.get(beat.uttIds[0]);
    const name = store.speakerName(first);
    const el = h("article", { class: beat.isUser ? "beat user" : "beat", dataset: { beatId: beat.id, spk: beat.speaker } });
    el.style.setProperty("--spk", store.speakerColor(beat.label, beat.isUser));
    const nameEl = h("span", { class: "name", text: name });
    const time = h("time", { class: "beat-time", datetime: first?.timestamp || "", text: fmtClock(first?.timestamp) });
    const who = h("div", { class: "beat-who", "aria-hidden": "true" }, nameEl, time, h("span", { class: "beat-status", text: "talking" }));
    const sr = h("span", { class: "sr-only", text: `${name}: ` });
    const text = h("p", { class: "beat-text", tabindex: "0", "aria-describedby": "beat-hint" });
    const plays = h("div", { class: "beat-plays" });
    const work = h("div", { class: "beat-work" });
    el.append(who, h("div", { class: "beat-body" }, sr, text, plays, work));
    const p = { el, head: who, name: nameEl, sr, time, text, plays, work };
    parts.set(beat.id, p);
    for (const id of beat.uttIds) appendUtt(p, store.uttById.get(id));
    markBackchannel(beat, p);
    return p;
  }

  function trackBeat(el) {
    beatEls.push(el);
    if (beatEls.length > SETTLE_AFTER) beatEls[beatEls.length - 1 - SETTLE_AFTER].classList.add("settled");
  }

  function buildSep(text, extra = {}) {
    return h("div", { class: "sep", role: "separator", ...extra }, h("span", { class: "sep-text", text }));
  }

  function buildDivider(t) {
    return buildSep(`${t.topic} · ${fmtClock(t.ts)}`, { "aria-label": `New topic: ${t.topic}`, dataset: { anchor: t.anchor_utterance_id } });
  }

  function buildJoined(j) {
    return buildSep(`You joined at ${fmtClock(j.ts)}`, { dataset: { joined: "1" } });
  }

  // New finished content goes above any pending live turns.
  function appendToSpine(node) {
    const pending = spine.querySelector(":scope > .pending");
    spine.insertBefore(node, pending);
  }

  function refreshHead(beatId) {
    const p = parts.get(beatId);
    const beat = store.beatById.get(beatId);
    if (!p || !beat) return;
    const prev = p.el.previousElementSibling;
    p.el.classList.toggle("cont", !!prev && prev.classList.contains("beat") && !prev.classList.contains("pending") && prev.dataset.spk === beat.speaker);
  }

  // ── Partials ────────────────────────────────────────────────────────────

  function dropPartial(rec) {
    if (!rec) return;
    if (rec.pendingEl) {
      rec.pendingEl.remove();
      return;
    }
    rec.gap?.remove();
    rec.span.remove();
    parts.get(rec.beatId)?.el.classList.remove("talking");
  }

  function takePartial(stream) {
    const rec = partials.get(stream) || null;
    partials.delete(stream);
    return rec;
  }

  function showPartial(d) {
    const stream = d.stream || "loopback";
    const text = String(d.text || "").trim();
    schedule(() => {
      const rec = partials.get(stream);
      if (!text) {
        dropPartial(takePartial(stream));
        return;
      }
      if (rec) {
        rec.textEl.textContent = text;
        return;
      }
      const lastBeat = store.beats[store.beats.length - 1] || null;
      const lastUtt = lastBeat ? store.uttById.get(lastBeat.uttIds[lastBeat.uttIds.length - 1]) : null;
      const speaking = ctx.speakingName?.() || null;
      const where = partialPlacement({
        stream,
        isUser: !!d.is_user,
        speaking: d.is_user ? null : speaking,
        now: transport.now(),
        last: lastBeat && parts.has(lastBeat.id) ? {
          source: lastBeat.source,
          isUser: lastBeat.isUser,
          closed: lastBeat.sealed || store.joinedAfter?.uttId === lastUtt?.id,
          lastTs: tsMs(lastUtt?.timestamp),
          name: store.speakerName(lastUtt),
        } : null,
      });
      const textEl = h("span", { class: "partial-text", text });
      const span = h("span", { class: "partial", "aria-hidden": "true" }, textEl, h("span", { class: "caret" }));
      if (where === "append") {
        const p = parts.get(lastBeat.id);
        const gap = document.createTextNode(" ");
        p.text.append(gap, span);
        p.el.classList.add("talking");
        partials.set(stream, { beatId: lastBeat.id, gap, span, textEl, pendingEl: null });
        return;
      }
      const name = d.is_user ? "You" : speaking || "…";
      const el = h("article", { class: d.is_user ? "beat pending talking user" : "beat pending talking", "aria-hidden": "true" },
        h("div", { class: "beat-who" }, h("span", { class: "name", text: name }), h("span", { class: "beat-status", text: "talking" })),
        h("div", { class: "beat-body" }, h("p", { class: "beat-text" }, span)));
      spine.append(el);
      partials.set(stream, { beatId: null, gap: null, span, textEl, pendingEl: el });
    });
  }

  // ── Full render (reset / reconnect) ─────────────────────────────────────

  function renderAll() {
    if (raf) cancelAnimationFrame(raf);
    raf = 0;
    queue = [];
    parts.clear();
    dividers.clear();
    partials.clear();
    beatEls.length = 0;
    const frag = document.createDocumentFragment();
    let prevKey = null;
    const joined = store.joinedAfter;
    for (const beat of store.beats) {
      const p = buildBeat(beat);
      const brk = store.breaks.get(beat.uttIds[0]);
      if (brk) {
        const d = buildDivider(brk);
        dividers.set(beat.uttIds[0], d);
        frag.append(d);
        prevKey = null;
      }
      p.el.classList.toggle("cont", prevKey === beat.speaker);
      prevKey = beat.speaker;
      frag.append(p.el);
      beatEls.push(p.el);
      if (joined && beat.uttIds.includes(joined.uttId)) {
        frag.append(buildJoined(joined));
        prevKey = null;
      }
    }
    for (const el of beatEls.slice(0, -SETTLE_AFTER)) el.classList.add("settled");
    spine.replaceChildren(frag);
    setAtEnd(true);
    pinEnd();
  }

  store.on("reset", renderAll);

  // ── Live events ─────────────────────────────────────────────────────────

  store.on("utterance", ({ utt, beat, isNewBeat }) => schedule(() => {
    const rec = takePartial(utt.source || "loopback");
    if (isNewBeat) {
      dropPartial(rec);
      const p = buildBeat(beat);
      if (store.breaks.has(utt.id)) {
        const d = buildDivider(store.breaks.get(utt.id));
        dividers.set(utt.id, d);
        appendToSpine(d);
      }
      appendToSpine(p.el);
      trackBeat(p.el);
      refreshHead(beat.id);
      return;
    }
    const p = parts.get(beat.id);
    if (!p) return;
    if (rec && rec.beatId === beat.id) {
      rec.span.replaceWith(uttSpan(utt));
      p.el.classList.remove("talking");
    } else {
      dropPartial(rec);
      appendUtt(p, utt);
    }
    markBackchannel(beat, p);
  }));

  store.on("split", ({ from, to }) => schedule(() => {
    const src = parts.get(from.id);
    if (!src) return;
    const moved = new Set(to.uttIds);
    for (const span of [...src.text.querySelectorAll(".utt")]) {
      if (!moved.has(span.dataset.uid)) continue;
      const prev = span.previousSibling;
      if (prev && prev.nodeType === Node.TEXT_NODE) prev.remove();
      span.remove();
    }
    const p = buildBeat(to);
    src.el.after(p.el);
    trackBeat(p.el);
    markBackchannel(from, src);
    refreshHead(to.id);
  }));

  store.on("topic", (t) => {
    if (!t.beat_break || !t.anchor_utterance_id) return;
    schedule(() => {
      const anchorId = t.anchor_utterance_id;
      if (dividers.has(anchorId)) return;
      const brk = store.breaks.get(anchorId);
      const beat = store.beatOfUtterance(anchorId);
      const p = beat && parts.get(beat.id);
      if (!brk || !p) return;
      const d = buildDivider(brk);
      spine.insertBefore(d, p.el);
      dividers.set(anchorId, d);
      refreshHead(beat.id);
    });
  });

  store.on("speaker", () => schedule(() => {
    for (const [beatId, p] of parts) {
      const beat = store.beatById.get(beatId);
      if (!beat) continue;
      const name = store.speakerName(store.uttById.get(beat.uttIds[0]));
      p.name.textContent = name;
      p.sr.textContent = `${name}: `;
      p.el.dataset.spk = beat.speaker;
    }
  }));

  store.on("capture", () => {
    if (store.isListening) return;
    schedule(() => {
      for (const rec of partials.values()) dropPartial(rec);
      partials.clear();
    });
  });

  return {
    getParts: (beatId) => parts.get(beatId),
    isAtBottom: () => atEnd,
    shouldStick: () => atEnd && !ctx.actions?.hasSelection(),
    onBottomChange: (fn) => bottomListeners.push(fn),
    schedule,
    mutate,
    keepBottom: mutate,
    scrollToBottom() { if (atEnd) pinEnd(); },
    jumpToLive() {
      scroller.scrollTo({ top: REVERSED ? 0 : scroller.scrollHeight, behavior: "smooth" });
    },
    flash(el) {
      if (!el) return;
      intentUntil = performance.now() + 1500;
      el.scrollIntoView({ block: "center", behavior: "smooth" });
      el.classList.remove("flash");
      void el.offsetWidth;
      el.classList.add("flash");
    },
    partial: showPartial,
  };
}
```

- [ ] **Step 3: Route partials; delete `partials.js`.** In `app.js`, delete the `initPartials` import, `const partials = initPartials();`, and the `partials.handle` line. Change `if (topic === "transcript.partial") return;` to:

```js
      if (topic === "transcript.partial") {
        if (!buffer) ctx.conv.partial(data || {});
        return;
      }
```

  Run `git rm web/static/js/partials.js`.

- [ ] **Step 4: Plays go through the writer.** In `plays.js`, wrap the body of `store.on("play", ({ play, isNew }) => { … })` so that everything after the `if (!isCard(play)) {…}` block runs inside `conv.schedule(() => { … })`. Replace the tail with:

```js
    conv.schedule(() => {
      if (isNew) store.sealBeatOf(play.anchor_utterance_id);
      const prev = playBeat.get(play.id);
      const beatId = attach(play);
      syncPlay(play.id);
      if (prev && prev !== beatId) renderBeat(prev);
      if (beatId) renderBeat(beatId);
      if (!isNew) return;
      announce(play);
      if (play.origin === "tap" && !conv.isAtBottom()) mainViews.get(play.id)?.root.scrollIntoView({ block: "nearest", behavior: "smooth" });
    });
```

  Delete the now-unused `const stick = conv.shouldStick();`.

- [ ] **Step 5: CSS.** Replace the `.scroller` rule and delete the `/* Live partial transcript lines */` block (`.live-lines`, `.live-line*`, `.live-dot`, `@keyframes live-pulse` and its reduced-motion line). Add:

```css
.scroller {
  flex: 1 1 auto; min-height: 0; overflow-y: auto; overscroll-behavior: contain;
  display: flex; flex-direction: column-reverse; overflow-anchor: none;
}
.scroller:focus { outline: none; }
.column { width: 100%; margin-bottom: auto; padding-bottom: clamp(96px, 22vh, 220px); }
.partial-text { color: var(--text-3); }
.caret { display: inline-block; width: 2px; height: 1.1em; margin-left: 3px; vertical-align: -0.18em; background: var(--accent); animation: caret 1s steps(1) infinite; }
@keyframes caret { 0%, 49% { opacity: 1; } 50%, 100% { opacity: 0; } }
.beat.pending .name { color: var(--text-3); }
```

  (The existing reduced-motion rule already stops the caret and pulse animations.) If Task 10.1 chose NORMAL mode, drop `display: flex; flex-direction: column-reverse;` and `margin-bottom: auto;` and set `REVERSED = false`.

- [ ] **Step 6: Check it in the demo, both the golden path and the edges.** On `/?demo=1` press Start, then use `&speed=4`:
  - Live words appear in gray at the end of the speaker's paragraph with a clay caret. The name shows "talking". When the final line lands, the words turn normal in place with no jump.
  - A new speaker's partial gets its own "…" turn, which becomes their named beat.
  - The newest line sits about a fifth of the way above the composer.
  - Scroll up with the wheel, then run `document.elementFromPoint(innerWidth/2, 200).textContent` twice, 10 s apart: same line.
  - The "N new · Live" pill appears; tap it and it glides to the end.
  - Click **Join mid-call**: no stray pending "…" turns, and one "You joined".
  - Press Stop: any live gray text disappears.
  - Performance panel at speed 4 for 20 s: no transcript frame over 16 ms, and no layout shift on existing lines when a final replaces a partial.
  - `?demo=1&stress=2000&join=1` scrolls smoothly (settled beats use content-visibility).
- [ ] **Step 7: Commit**

```bash
git add -A web/static
git commit -m "ui: live words land in their turn; one writer keeps the transcript steady"
```

---

# PR 11 · Recap (`pr11-recap`, stacked on pr10)

### Task 11.1: Backend: `open_question` on `collab.topic`

**Files:**
- Modify: `src/sophist/collab/plays.py` (`FastRound`, `fast_round_schema`, `parse_fast_round`, new `parse_open_question`)
- Modify: `src/sophist/collab/fastlane.py:60-70` (prompt), `:343-357` (grounding and publish)
- Modify: `tests/brain_fakes.py:134-146` (`fast_reply`), `tests/test_fastlane.py:108-111` (contract key set)
- Test: `tests/test_fastlane.py` (new tests)
- Modify: `docs/sidekick-contract.md` (the `collab.topic` section)

**Interfaces:**
- Produces: `FastRound.open_question: str | None`; `OPEN_QUESTION_MAX = 90`; the `collab.topic` payload key `"open_question": str | null`.

- [ ] **Step 1: Write the failing tests** (append to `tests/test_fastlane.py`):

```python
async def test_open_question_published_capped_and_grounded() -> None:
    long_q = "Speaker B: is staging traffic realistic enough to trust the rollback timing we measured last week?"
    provider = ScriptedProvider(replies=[fast_reply(open_question=long_q)])
    p = make_pipeline(provider)
    q = await p._bus.open_queue([Topics.COLLAB_TOPIC])
    await _feed(p, utt("u1", "Alice", LONG), utt("u2", "Bob", "staging traffic isn't realistic though"))
    await p.fast.run_round()
    (ev,) = await _drain(q)
    oq = ev.payload["open_question"]
    assert oq is not None and len(oq) <= 90 and oq.startswith("Speaker B: is staging traffic")


async def test_open_question_dropped_when_ungrounded_or_not_text() -> None:
    for bad in ["Speaker A: do quantum pineapples dream?", 42, "", None]:
        provider = ScriptedProvider(replies=[fast_reply(open_question=bad)])
        p = make_pipeline(provider)
        q = await p._bus.open_queue([Topics.COLLAB_TOPIC])
        await _feed(p, utt("u1", "Alice", LONG), utt("u2", "Bob", "staging traffic isn't realistic though"))
        await p.fast.run_round()
        (ev,) = await _drain(q)
        assert ev.payload["open_question"] is None, bad
```

  Also add `"open_question"` to the expected key set in `test_topic_published_with_contract_shape_and_verified_catchup`, and add `"open_question": None,` to `fast_reply`'s `base` in `tests/brain_fakes.py`.

- [ ] **Step 2: Run the tests.** `uv run pytest tests/test_fastlane.py -q` fails: `KeyError: 'open_question'`, plus the key-set mismatch.

- [ ] **Step 3: Implement in `plays.py`.** Add the field `open_question: str | None = None` to `FastRound` after `gist`. In `fast_round_schema`, add the property after `"gist"`:

```python
            "open_question": {"anyOf": [{"type": "string"}, {"type": "null"}]},
```

  and add `"open_question"` to `required` after `"gist"`. Below `parse_gist`, add:

```python
OPEN_QUESTION_MAX = 90


def parse_open_question(item: Any, lines: Sequence[BufferedLine], rejected: list[str]) -> str | None:
    """One question someone asked that nobody has answered yet, or None.
    A leading speaker label must be one in the transcript (like gist)."""
    if not isinstance(item, str):
        return None
    text = " ".join(item.split())
    if not text:
        return None
    speakers = {l.speaker for l in lines}
    m = _GIST_WHO.match(text)
    if m and m.group(1).strip() not in speakers:
        rejected.append(f"open_question:{text[:40]}")
        return None
    return clip(text, OPEN_QUESTION_MAX)
```

  In `parse_fast_round`, after `gist = parse_gist(...)`, add `open_question = parse_open_question(raw.get("open_question"), lines, rejected)`, and pass `open_question=open_question,` into `FastRound(...)`.

- [ ] **Step 4: Implement in `fastlane.py`.** In `FAST_SYSTEM`, after the `gist:` line, add:

```
open_question: a question someone asked in the transcript that nobody has answered yet, under 14 words, starting with the speaker label exactly as written ("Speaker B: is the lighting real or generated?"); null if none.
```

  After the `parsed.gist = [...]` grounding line, add:

```python
        if parsed.open_question and not topic_grounded(parsed.open_question.split(": ", 1)[-1], lines):
            parsed.open_question = None
```

  In the `publish_topic` dict, add `"open_question": parsed.open_question,` after `"gist": parsed.gist,`.

- [ ] **Step 5: Run the tests.** `uv run pytest tests/test_fastlane.py -q` passes, then `uv run pytest -q` (all green; there's no GPU here).
- [ ] **Step 6: Update the contract.** In `docs/sidekick-contract.md`, add `"open_question":"Speaker B: is staging traffic realistic enough?",` to the `collab.topic` JSON example after `"gist"`. After the `catchup`/`gist` sentence, add: `` `open_question` is one unanswered question from the buffer (≤ 90 chars, same pseudonyms as `gist`) or null; the UI hides the row when it is null or absent. ``
- [ ] **Step 7: Commit**

```bash
git switch -c pr11-recap
git add src/sophist/collab/plays.py src/sophist/collab/fastlane.py tests/brain_fakes.py tests/test_fastlane.py docs/sidekick-contract.md
git commit -m "brain: topic carries one open question for the recap"
```

### Task 11.2: Recap model (logic)

**Files:**
- Create: `web/static/js/logic/recap.js`
- Test: `web/tests/recap.test.js`
- Modify: `web/static/js/modes.js` (add `MODE_WORDS`)

**Interfaces:**
- Produces:
  - `MODE_WORDS[mode] → string` in `modes.js`.
  - `resolvePseudonyms(text, resolve)`: replaces each `Speaker X` or `You` token via `resolve(token)`.
  - `recapModel(topic, resolveWho) → { topic: string, bullets: [{who, text}], openQuestion: string | null }`.
  - `ageWords(ms) → "just now" | "40 s ago" | "3 min ago"`.
  - `minutesWords(ms) → "14 min" | "1 h 5 min"`.

- [ ] **Step 1: Write the failing tests**

`web/tests/recap.test.js`:
```js
import { test } from "node:test";
import assert from "node:assert/strict";
import { recapModel, resolvePseudonyms, ageWords, minutesWords } from "../static/js/logic/recap.js";
import { MODE_WORDS } from "../static/js/modes.js";

const names = { "Speaker A": "siaarzh", "Speaker B": "PabloGFX", You: "You" };
const resolve = (w) => names[w] || w;

test("gist points split into who and text with real names", () => {
  const m = recapModel({ topic: "Streaming", gist: ["Speaker A: thinks it makes sense", "no label here"], open_question: null }, resolve);
  assert.deepEqual(m.bullets, [{ who: "siaarzh", text: "thinks it makes sense" }, { who: "", text: "no label here" }]);
  assert.equal(m.openQuestion, null);
});

test("older backend: no open_question, no gist", () => {
  const m = recapModel({ topic: "Streaming" }, resolve);
  assert.deepEqual(m, { topic: "Streaming", bullets: [], openQuestion: null });
  assert.deepEqual(recapModel(null, resolve), { topic: "", bullets: [], openQuestion: null });
});

test("open question names are resolved inline", () => {
  const m = recapModel({ topic: "t", open_question: "Speaker A: is the lighting on Speaker B real?" }, resolve);
  assert.equal(m.openQuestion, "siaarzh: is the lighting on PabloGFX real?");
  assert.equal(resolvePseudonyms("You and Speaker B", resolve), "You and PabloGFX");
});

test("time words", () => {
  assert.equal(ageWords(5_000), "just now");
  assert.equal(ageWords(40_000), "40 s ago");
  assert.equal(ageWords(185_000), "3 min ago");
  assert.equal(minutesWords(14 * 60_000), "14 min");
  assert.equal(minutesWords(65 * 60_000), "1 h 5 min");
  assert.equal(minutesWords(20_000), "0 min");
});

test("mode words", () => {
  assert.equal(MODE_WORDS.casual, "Casual hangout");
  assert.equal(MODE_WORDS.unknown, "Listening");
});
```

- [ ] **Step 2: Run it.** `node --test web/tests/recap.test.js` fails (module missing).

- [ ] **Step 3: Implement.** In `modes.js`, add:

```js
export const MODE_WORDS = {
  unknown: "Listening",
  casual: "Casual hangout",
  debate: "Debate",
  interview_candidate: "Interview, you answering",
  interview_interviewer: "Interview, you asking",
  meeting: "Meeting",
  support: "Support call",
};
```

`web/static/js/logic/recap.js`:
```js
// The recap block's data, with no DOM: topic, gist bullets with real names,
// and the open question. Pseudonyms ("Speaker A", "You") come from the
// brain; resolveWho maps one to a display name.

const PSEUDONYM = /\b(Speaker [A-Z]{1,2}|You)\b/g;
const WHO = /^([^:]{1,24}):\s*(.+)$/;

export function resolvePseudonyms(text, resolveWho) {
  return String(text || "").replace(PSEUDONYM, (w) => resolveWho(w) || w);
}

export function recapModel(topic, resolveWho) {
  const t = topic || {};
  const gist = Array.isArray(t.gist) ? t.gist.filter((g) => typeof g === "string" && g.trim()) : [];
  const bullets = gist.map((g) => {
    const m = WHO.exec(g);
    return m ? { who: resolveWho(m[1].trim()) || m[1].trim(), text: m[2] } : { who: "", text: g };
  });
  const oq = typeof t.open_question === "string" && t.open_question.trim() ? resolvePseudonyms(t.open_question.trim(), resolveWho) : null;
  return { topic: t.topic || "", bullets, openQuestion: oq };
}

export function ageWords(ms) {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 15) return "just now";
  if (s < 60) return `${s} s ago`;
  return `${Math.round(s / 60)} min ago`;
}

export function minutesWords(ms) {
  const m = Math.max(0, Math.floor(ms / 60000));
  return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${m % 60} min`;
}
```

- [ ] **Step 4: Run it.** `node --test web/tests/` passes.
- [ ] **Step 5: Commit**

```bash
git add web/static/js/logic/recap.js web/tests/recap.test.js web/static/js/modes.js
git commit -m "ui: recap model (gist bullets, open question, time words)"
```

### Task 11.3: Recap block replaces the headline

**Files:**
- Create: `web/static/js/recap.js`
- Delete: `web/static/js/headline.js`
- Modify: `web/static/index.html` (the `#headline` section), `web/static/js/app.js` (init), `web/static/js/topbar.js` (`renderMode` label), `web/static/css/main.css`

**Interfaces:**
- Consumes: `recapModel`, `ageWords`, `minutesWords`, `MODE_WORDS`, `effectiveMode`, `store.resolveSpeaker`, `store.topic`, `store.capture.started_at`, `transport.now()`.
- Produces: `ctx.recap = { render() }`. DOM ids: `#recap`, `#mode-chip` (button, still wired by `topbar.js`), `#mode-label`, `#recap-meta`, `#recap-topic`, `#recap-toggle`, `#recap-body`, `#recap-bullets`, `#recap-open`.

- [ ] **Step 1: HTML.** Replace `<section id="headline" …>…</section>` with:

```html
  <section id="recap" class="recap" aria-label="What's going on">
    <div class="recap-inner">
      <div class="recap-head">
        <p class="recap-meta"><button id="mode-chip" class="recap-mode" type="button" aria-haspopup="dialog" aria-expanded="false" aria-controls="mode-pop"><span id="mode-label">Listening</span></button><span id="recap-meta"></span></p>
        <button id="recap-toggle" class="btn btn-quiet recap-toggle" type="button" aria-expanded="true" aria-controls="recap-body">Hide recap</button>
      </div>
      <h2 id="recap-topic" class="recap-topic">Press Start to listen in</h2>
      <div id="recap-body" class="recap-body">
        <ul id="recap-bullets" class="recap-bullets"></ul>
        <p id="recap-open" class="recap-open" hidden></p>
      </div>
    </div>
  </section>
```

- [ ] **Step 2: `recap.js`**

```js
// Recap under the top bar: mode in words, minutes in, freshness, the topic,
// up to three gist bullets with real names, and one open question.

import { $, h, storageGet, storageSet, tsMs } from "./dom.js";
import { recapModel, ageWords, minutesWords } from "./logic/recap.js";

const OPEN_KEY = "sophist:recap-open";
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

export function initRecap(ctx) {
  const { store, transport } = ctx;
  const root = $("recap");
  const meta = $("recap-meta");
  const topicEl = $("recap-topic");
  const bullets = $("recap-bullets");
  const openEl = $("recap-open");
  const body = $("recap-body");
  const toggle = $("recap-toggle");
  let shownTopic = null;

  const short = () => window.innerHeight < 700;
  let open = storageGet(OPEN_KEY, null);

  function isOpen() {
    return open === null ? !short() : open === true;
  }

  function renderOpen() {
    const o = isOpen();
    body.hidden = !o;
    toggle.textContent = o ? "Hide recap" : "Show recap";
    toggle.setAttribute("aria-expanded", String(o));
  }

  toggle.addEventListener("click", () => {
    open = !isOpen();
    storageSet(OPEN_KEY, open);
    renderOpen();
  });

  function placeholder() {
    if (!store.isListening) return store.utterances.length ? "Not listening" : "Press Start to listen in";
    return "Listening. The topic shows up after a few lines.";
  }

  function renderMeta() {
    const bits = [];
    const start = tsMs(store.capture?.started_at);
    if (store.isListening && !Number.isNaN(start)) bits.push(minutesWords(transport.now() - start));
    const ts = tsMs(store.topic?.ts);
    if (store.topic?.topic && !Number.isNaN(ts)) bits.push(`updated ${ageWords(transport.now() - ts)}`);
    meta.textContent = bits.length ? ` · ${bits.join(" · ")}` : "";
  }

  function render() {
    const m = recapModel(store.topic, (w) => store.resolveSpeaker(w));
    const text = m.topic || placeholder();
    root.classList.toggle("placeholder", !m.topic);
    if (text !== shownTopic) {
      shownTopic = text;
      topicEl.textContent = text;
      if (!reduceMotion.matches) {
        topicEl.classList.remove("fade");
        void topicEl.offsetWidth;
        topicEl.classList.add("fade");
      }
    }
    bullets.replaceChildren(...m.bullets.map((b) => h("li", {},
      b.who ? h("b", { class: "recap-who", text: b.who }) : null,
      b.who ? " " : null,
      b.text)));
    bullets.hidden = m.bullets.length === 0;
    openEl.hidden = !m.openQuestion;
    openEl.replaceChildren(...(m.openQuestion ? [h("span", { class: "recap-open-label", text: "Still open" }), ` · ${m.openQuestion}`] : []));
    renderMeta();
  }

  store.on("reset", render);
  store.on("topic", render);
  store.on("speaker", render);
  store.on("capture", render);
  store.on("utterance", () => { if (!store.topic?.topic) render(); });
  setInterval(renderMeta, 5000);
  window.addEventListener("resize", () => { if (open === null) renderOpen(); });

  renderOpen();
  render();
  return { render };
}
```

- [ ] **Step 3: Wire it.** In `app.js`, replace the `initHeadline` import and call with `import { initRecap } from "./recap.js";` and `ctx.recap = initRecap(ctx);`. Run `git rm web/static/js/headline.js`. In `topbar.js`, import `MODE_WORDS` and in `renderMode` set `modeLabel.textContent = MODE_WORDS[m.mode] || label;`. Delete the `--conf` `setProperty` line.

- [ ] **Step 4: CSS.** Delete every `.headline*`, `.hl-*`, `#hl-emoji*`, `.mode-chip*`, `.mode-conf`, `.ticker*`, `.tk-*` rule and keyframe (`hl-bump`, `hl-pulse`, `hl-in`, `ticker`), plus their phone and reduced-motion overrides. Add:

```css
.recap { flex-shrink: 0; background: var(--bg); border-bottom: 0.5px solid var(--line); }
.recap-inner { max-width: var(--column); margin: 0 auto; padding: 28px var(--gutter) 22px; display: flex; flex-direction: column; gap: 10px; }
.recap-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.recap-meta { margin: 0; font-size: 13px; color: var(--text-3); }
.recap-mode { padding: 0; border: 0; background: none; color: var(--text-2); font-weight: 500; text-decoration: underline dotted var(--line-strong); text-underline-offset: 3px; }
.recap-mode:hover { color: var(--text); }
.recap-toggle { height: 36px; padding: 0 10px; border: 0; color: var(--text-2); }
.recap-topic { margin: 0; font: 500 30px/1.25 var(--serif); color: var(--text); text-wrap: balance; overflow-wrap: anywhere; }
.recap.placeholder .recap-topic { color: var(--text-3); font-size: 22px; }
.recap-topic.fade { animation: recap-fade 150ms ease; }
@keyframes recap-fade { from { opacity: 0; } }
.recap-body { display: flex; flex-direction: column; gap: 10px; }
.recap-bullets { margin: 0; padding: 0 0 0 20px; display: flex; flex-direction: column; gap: 6px; font-size: 16px; line-height: 1.55; color: var(--text-2); }
.recap-bullets li { padding-left: 4px; }
.recap-who { font-weight: 600; color: var(--text); }
.recap-open { margin: 0; padding: 12px 16px; border-radius: 10px; background: var(--sunk); font-size: 15px; line-height: 1.5; color: var(--text-2); overflow-wrap: anywhere; }
.recap-open-label { font-weight: 600; color: var(--accent-text); }
@media (max-width: 600px) {
  .recap-inner { padding: 16px var(--gutter) 14px; }
  .recap-topic { font-size: 22px; }
}
```

- [ ] **Step 5: Check it in the demo.** On `/?demo=1&join=1`:
  - Recap: "Meeting · N min · updated just now", a serif topic, and up to three bullets with Alice/Bob/You (not "Speaker A"), bold.
  - The demo fixture has no `open_question` yet, so there's no "Still open" row (the older-backend path). Now add `"open_question": "Speaker B: is a five percent canary enough?"` to the last `collab.topic` in `web/static/fixtures/demo-session.json` (commit this; it's demo data) and reload. The row reads "Still open · Bob: is a five percent canary enough?".
  - Rename a speaker in the dev console's Speakers tab: the bullet and open-question names update.
  - Hide recap, then reload: it stays hidden.
  - At 375 × 667 it starts collapsed.
  - Paste a 200-character unbroken string into the fixture's `open_question` and reload at 375 px: no horizontal scroll. Then revert that string, but keep the normal question.
  - The mode name opens the mode popover.
- [ ] **Step 6: Commit**

```bash
git add -A web/static
git commit -m "ui: recap with gist bullets and still-open question replaces the ticker"
```

---

# PR 12 · Callouts (`pr12-callouts`, stacked on pr11)

### Task 12.1: Callout rules (logic)

**Files:**
- Create: `web/static/js/logic/callouts.js`
- Test: `web/tests/callouts.test.js`

**Interfaces:**
- Produces:
  - `calloutLook(play) → "term" | "earlier" | "suggest" | "angle" | "away" | "quiet" | "thread"`.
  - `wordCount(s) → number`.
  - `stripYouCould(title) → string`.
  - `suggestLabel(play, anchorName) → string`.
  - `findTerm(text, quote) → {start, end} | null` (case-insensitive, whole words, punctuation and whitespace between words ignored).
  - `pickExpanded(cards, now, staleMs) → id | null`, where `cards` is `[{id, ts, dismissed}]` oldest first. It returns the newest non-dismissed, non-stale id.

- [ ] **Step 1: Write the failing tests**

`web/tests/callouts.test.js`:
```js
import { test } from "node:test";
import assert from "node:assert/strict";
import { calloutLook, stripYouCould, suggestLabel, findTerm, pickExpanded } from "../static/js/logic/callouts.js";

test("kinds map to looks", () => {
  const L = (kind, extra = {}) => calloutLook({ kind, quote: "a b c d e f", ...extra });
  assert.equal(L("fact", { quote: "HDR" }), "term");
  assert.equal(L("explain", { quote: "the stripe webhook bug" }), "term");
  assert.equal(L("fact"), "quiet");
  assert.equal(L("remind"), "earlier");
  assert.equal(L("ask"), "suggest");
  assert.equal(L("point"), "suggest");
  assert.equal(L("scaffold"), "suggest");
  assert.equal(L("counter"), "angle");
  assert.equal(L("steelman"), "angle");
  assert.equal(L("check", { verdict: "contradicts" }), "angle");
  assert.equal(L("check", { verdict: "unclear" }), "angle");
  assert.equal(L("check", { verdict: "supports" }), "quiet");
  assert.equal(L("catchup"), "away");
  assert.equal(L("answer", { parent_id: "p1" }), "thread");
  assert.equal(calloutLook(null), "thread");
});

test("strip the 'You could' lead-in", () => {
  assert.equal(stripYouCould("You could ask what error budget Bob would accept"), "What error budget Bob would accept");
  assert.equal(stripYouCould("You could counter: dual-write takes no long locks"), "Dual-write takes no long locks");
  assert.equal(stripYouCould("Strongest version of your offer"), "Strongest version of your offer");
});

test("labels name who to ask", () => {
  assert.equal(suggestLabel({ kind: "ask" }, "Bob"), "You could ask Bob");
  assert.equal(suggestLabel({ kind: "ask" }, "You"), "You could ask");
  assert.equal(suggestLabel({ kind: "point" }, "Bob"), "You could say");
  assert.equal(suggestLabel({ kind: "counter" }, "Bob"), "Another angle");
});

test("findTerm matches whole words, ignoring case and punctuation", () => {
  const text = "Yes, because it's H.D.R. no, because it's HDR and the Stripe webhook-bug";
  const r = findTerm(text, "hdr");
  assert.equal(text.slice(r.start, r.end), "HDR");
  const r2 = findTerm(text, "stripe webhook bug");
  assert.equal(text.slice(r2.start, r2.end), "Stripe webhook-bug");
  assert.equal(findTerm("HDRI is different", "HDR"), null);
  assert.equal(findTerm("anything", ""), null);
});

test("one card open: the newest fresh, undismissed one", () => {
  const now = 1_000_000;
  const cards = [
    { id: "a", ts: now - 60_000, dismissed: false },
    { id: "b", ts: now - 30_000, dismissed: false },
    { id: "c", ts: now - 10_000, dismissed: true },
  ];
  assert.equal(pickExpanded(cards, now, 300_000), "b");
  assert.equal(pickExpanded([{ id: "x", ts: now - 400_000, dismissed: false }], now, 300_000), null);
  assert.equal(pickExpanded([], now, 300_000), null);
});
```

- [ ] **Step 2: Run it.** `node --test web/tests/callouts.test.js` fails (module missing).

- [ ] **Step 3: Implement**

`web/static/js/logic/callouts.js`:
```js
// How each play shows up next to the line that caused it (spec §5), with
// no DOM. Quietest first: term, earlier, quiet row; then suggest/angle
// cards (one open at a time); away for catch-ups; thread = drawer only.

export function wordCount(s) {
  return String(s || "").split(/\s+/).filter(Boolean).length;
}

export function calloutLook(play) {
  if (!play || play.parent_id) return "thread";
  switch (play.kind) {
    case "catchup": return "away";
    case "remind": return "earlier";
    case "ask": case "point": case "scaffold": return "suggest";
    case "counter": case "steelman": return "angle";
    case "check": return play.verdict === "contradicts" || play.verdict === "unclear" ? "angle" : "quiet";
    case "fact": case "explain": {
      const n = wordCount(play.quote);
      return n >= 1 && n <= 4 ? "term" : "quiet";
    }
    default: return "quiet";
  }
}

const LEAD = /^you could (?:ask|say|mention|add|counter|note|point out|suggest)\b[:,]?\s*/i;

export function stripYouCould(title) {
  const t = String(title || "").trim();
  const rest = t.replace(LEAD, "");
  return rest === t ? t : rest.charAt(0).toUpperCase() + rest.slice(1);
}

export function suggestLabel(play, anchorName) {
  if (calloutLook(play) === "angle") return "Another angle";
  if (play.kind === "ask") return anchorName && anchorName !== "You" ? `You could ask ${anchorName}` : "You could ask";
  return "You could say";
}

const WORD = /[\p{L}\p{N}']+/gu;

export function findTerm(text, quote) {
  const words = String(quote || "").toLowerCase().match(WORD);
  if (!words) return null;
  const esc = (w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const re = new RegExp(`(?<![\\p{L}\\p{N}'])${words.map(esc).join("[^\\p{L}\\p{N}']+")}(?![\\p{L}\\p{N}'])`, "iu");
  const m = re.exec(String(text || ""));
  return m ? { start: m.index, end: m.index + m[0].length } : null;
}

export function pickExpanded(cards, now, staleMs) {
  for (let i = cards.length - 1; i >= 0; i--) {
    const c = cards[i];
    if (c.dismissed) continue;
    if (now - c.ts > staleMs) return null;
    return c.id;
  }
  return null;
}
```

- [ ] **Step 4: Run it.** `node --test web/tests/` passes.
- [ ] **Step 5: Commit**

```bash
git switch -c pr12-callouts
git add web/static/js/logic/callouts.js web/tests/callouts.test.js
git commit -m "ui: callout rules (look per play, labels, term matching, one-card rule)"
```

### Task 12.2: Render callouts inline

**Files:**
- Create: `web/static/js/callouts.js` (DOM builders)
- Modify: `web/static/js/plays.js` (`renderBeat` uses looks; one-card rule; terms)
- Modify: `web/static/js/app.js` (the keyboard `moveCard` selector)
- Modify: `web/static/css/main.css`

**Interfaces:**
- Consumes: the 12.1 functions; `ctx.drawer.open(id, {from})`; `ctx.plays.dismiss(id)`; `copyText`, `toast`, `fmtClock`, `snippet` from `dom.js`; `ctx.conv.flash`, `ctx.conv.getParts`.
- Produces: `buildCallout(play, look, ctx, { expanded, onToggle }) → { root, look, setExpanded(bool) }`. Every callout root has `data-callout`, `data-play-id`, and a focusable primary control with class `callout-focus`.

- [ ] **Step 1: `callouts.js`**

```js
// DOM for one callout. Looks come from logic/callouts.js; plays.js decides
// placement and which card is open.

import { h, copyText, toast, fmtClock, snippet } from "./dom.js";
import { stripYouCould, suggestLabel } from "./logic/callouts.js";

// Local copy: importing plays.js here would make a cycle (plays imports us).
const SOURCE_LABEL = { notes: "notes", web: "web", wikipedia: "Wikipedia" };

function sourceText(play) {
  return play.source && play.source !== "model" ? SOURCE_LABEL[play.source] || play.source : "";
}

export function buildCallout(play, look, ctx, { expanded = false, onToggle } = {}) {
  const { store } = ctx;
  const anchor = store.uttById.get(play.anchor_utterance_id);
  const anchorName = anchor ? store.speakerName(anchor) : "";
  const root = h("div", { class: `callout callout-${look}`, dataset: { callout: look, playId: play.id } });
  const view = { root, look, setExpanded() {} };

  if (look === "term") {
    const src = sourceText(play);
    root.append(
      h("p", { class: "callout-gloss" }, h("b", { text: play.quote }), `: ${play.title}`),
      src ? h("span", { class: "callout-src", text: src }) : null,
      h("button", { class: "btn btn-quiet callout-focus callout-more", type: "button", onClick: () => ctx.drawer.open(play.id) }, "More"));
    return view;
  }

  if (look === "earlier") {
    const hit = play.quote ? store.utterances.find((u) => u.text.toLowerCase().includes(play.quote.toLowerCase())) : null;
    const line = h("p", { class: "callout-line" }, play.title);
    if (hit && hit.id !== play.anchor_utterance_id) {
      const at = h("button", { class: "callout-link callout-focus", type: "button" }, `at ${fmtClock(hit.timestamp)}`);
      at.addEventListener("click", () => ctx.conv.flash(document.querySelector(`.utt[data-uid="${CSS.escape(hit.id)}"]`)));
      line.append(" ", at);
    }
    root.append(line);
    return view;
  }

  if (look === "away") {
    const open = h("button", { class: "btn btn-primary callout-focus", type: "button", onClick: () => ctx.drawer.open(play.id) }, "Read");
    root.append(h("p", { class: "callout-line", text: play.title }), open);
    return view;
  }

  if (look === "quiet") {
    const row = h("button", { class: "callout-row callout-focus", type: "button", "aria-haspopup": "dialog" },
      h("span", { class: "callout-row-text", text: play.title }),
      sourceText(play) ? h("span", { class: "callout-src", text: sourceText(play) }) : null);
    row.addEventListener("click", () => ctx.drawer.open(play.id, { from: row }));
    root.append(row);
    return view;
  }

  // suggest / angle: a card with a one-line folded state
  const label = suggestLabel(play, anchorName);
  const text = look === "suggest" ? stripYouCould(play.title) : play.title;
  const why = play.quote ? `on “${snippet(play.quote, 40)}”` : anchorName ? `on ${anchorName}'s point at ${fmtClock(anchor?.timestamp)}` : "";
  const head = h("button", { class: "callout-head callout-focus", type: "button", "aria-expanded": String(expanded) },
    h("span", { class: "callout-label", text: label }),
    why ? h("span", { class: "callout-why", text: ` · ${why}` }) : null);
  head.addEventListener("click", () => onToggle?.(play.id));
  const body = h("p", { class: "callout-text", text });
  const copy = h("button", { class: "btn btn-quiet", type: "button" }, "Copy");
  copy.addEventListener("click", async () => toast((await copyText(text)) ? "Copied" : "Couldn't copy", { timeout: 2000 }));
  const dig = h("button", { class: "btn btn-quiet", type: "button", onClick: () => ctx.drawer.open(play.id, { from: dig }) }, "Dig in");
  const dismiss = h("button", { class: "btn btn-quiet callout-dismiss", type: "button", onClick: () => ctx.plays.dismiss(play.id) }, "Dismiss");
  const actions = h("div", { class: "callout-actions" }, copy, dig, dismiss);
  root.append(head, body, actions);
  view.setExpanded = (on) => {
    root.classList.toggle("folded", !on);
    head.setAttribute("aria-expanded", String(on));
  };
  view.setExpanded(expanded);
  return view;
}
```

- [ ] **Step 2: `plays.js`: use looks, the one-card rule and terms.**
  - Add imports: `import { calloutLook, findTerm, pickExpanded } from "./logic/callouts.js";` and `import { buildCallout } from "./callouts.js";`.
  - Add state: `let expandedCard = null; const termButtons = new Map(); // play id → button`.
  - Replace `buildView(play)` usage inside `renderBeat` with `viewFor(play)`, where:

```js
  const CARD_LOOKS = new Set(["suggest", "angle"]);

  function viewFor(play) {
    let v = mainViews.get(play.id);
    if (!v) {
      const look = calloutLook(play);
      v = buildCallout(play, look, ctx, { expanded: play.id === expandedCard, onToggle: toggleCard });
      mainViews.set(play.id, v);
    }
    return v;
  }

  function cardList() {
    return store.playOrder.map((id) => store.plays.get(id))
      .filter((p) => p && CARD_LOOKS.has(calloutLook(p)))
      .map((p) => ({ id: p.id, ts: tsMs(p.ts), dismissed: store.ui.dismissed.has(p.id) }));
  }

  function setExpanded(id) {
    expandedCard = id;
    for (const [pid, v] of mainViews) if (CARD_LOOKS.has(v.look)) v.setExpanded(pid === id);
  }

  function toggleCard(id) {
    setExpanded(expandedCard === id ? null : id);
  }

  // A short fact/explain becomes a dotted term in the line; its gloss shows
  // only once tapped (store.ui.revealed).
  function placeTerm(play) {
    if (termButtons.has(play.id)) return true;
    const span = document.querySelector(`.utt[data-uid="${CSS.escape(play.anchor_utterance_id || "")}"]`);
    const node = span?.firstChild;
    if (!node || node.nodeType !== Node.TEXT_NODE) return false;
    const r = findTerm(node.data, play.quote);
    if (!r) return false;
    const after = node.splitText(r.start);
    after.splitText(r.end - r.start);
    const btn = h("button", { class: "term", type: "button", "aria-expanded": "false", text: after.data });
    after.replaceWith(btn);
    btn.addEventListener("click", () => {
      const open = !store.ui.revealed.has(play.id);
      if (open) store.ui.revealed.add(play.id); else store.ui.revealed.delete(play.id);
      btn.setAttribute("aria-expanded", String(open));
      const beatId = playBeat.get(play.id);
      conv.mutate(() => { if (beatId) renderBeat(beatId); });
    });
    termButtons.set(play.id, btn);
    return true;
  }
```

  - In `renderBeat`, filter the ids before the visibility budget: skip `"thread"` looks; for `"term"`, call `placeTerm(play)`. If it returns true, include the play only when `store.ui.revealed.has(id)`, and exclude it from the `VISIBLE_UNEXPANDED` budget. If it returns false, treat the play as `"quiet"`: set `mainViews` for it with `buildCallout(play, "quiet", …)`.

```js
    const ids = [];
    for (const id of beatPlays.get(beatId) || []) {
      const play = store.plays.get(id);
      if (!play || store.ui.dismissed.has(id)) continue;
      const look = calloutLook(play);
      if (look === "thread") continue;
      if (look === "term" && placeTerm(play)) {
        if (store.ui.revealed.has(id)) ids.push(id);
        continue;
      }
      if (look === "term" && !mainViews.has(id)) mainViews.set(id, buildCallout(play, "quiet", ctx, {}));
      ids.push(id);
    }
```

    Keep the rest of `renderBeat` (the budget, the "+N earlier" button, `reconcile`), using `viewFor(store.plays.get(id))` in place of `buildView`.
  - In the `store.on("play")` scheduled body, after `renderBeat(beatId)`, add:

```js
      if (isNew && CARD_LOOKS.has(calloutLook(play))) setExpanded(pickExpanded(cardList(), transport.now(), STALE_MS));
```

  - In `dismiss(id)`, after `store.ui.dismissed.add(id);`, add `if (expandedCard === id) setExpanded(pickExpanded(cardList(), transport.now(), STALE_MS));`.
  - In the 15 s `setInterval`, replace the body with `if (expandedCard && isStale(store.plays.get(expandedCard), false)) setExpanded(null);`.
  - In reset, add `expandedCard = pickExpanded(cardList(), transport.now(), STALE_MS); termButtons.clear();`. Since reset rebuilds the beat DOM, terms are re-placed on the next `renderBeat`.
  - Delete `buildView`, `sync`'s uses of `.play-row`, and `syncPlay` body details that touch removed fields. Make `syncPlay(id)` just re-render the play's beat: `const b = playBeat.get(id); if (b) { mainViews.delete(id); conv.schedule(() => renderBeat(b)); }`.
  - Keep `KIND_LABEL`, `SOURCE_LABEL`, `VERDICT_LABEL` exports (the drawer and tray use them).
  - Change `elementOf` to `(id) => mainViews.get(id)?.root || termButtons.get(id) || null`.

- [ ] **Step 3: Keyboard.** In `app.js` `moveCard`, change the selector to `"#spine .callout-focus, #spine .term"`.

- [ ] **Step 4: CSS.** Delete the `/* plays */` rules for `.beat-plays .play…`, `.play-row*`, `.play-kind` inside beats, `.play-title`, `.play-src`, and `.play.stale*`. Keep `.play-kind`, `.play-text`, `.play-lines`, `.play-quote*`, `.play-link`, `.play-meta`, `.play-actions` and `.verdict*` (the drawer uses them). Add:

```css
.beat-plays:not(:empty) { margin: 12px 0 2px; display: flex; flex-direction: column; gap: 10px; }
.term { padding: 0; border: 0; border-bottom: 1.5px dotted var(--accent); background: none; color: inherit; font: inherit; line-height: 1.3; cursor: pointer; }
.term:hover, .term[aria-expanded="true"] { color: var(--accent-text); }
.callout-term { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 12px; padding: 12px 16px; border-radius: 10px; background: var(--surface); border: 0.5px solid var(--line); }
.callout-gloss { flex: 1 1 100%; margin: 0; font-size: 14px; line-height: 1.5; color: var(--text-2); }
.callout-gloss b { color: var(--text); }
.callout-src { font-size: 12px; color: var(--text-3); }
.callout-more { height: 32px; margin-left: auto; }
.callout-earlier .callout-line, .callout-line { margin: 0; font-size: 15px; line-height: 1.55; color: var(--text-2); }
.callout-link { height: 32px; padding: 0 4px; border: 0; background: none; color: var(--accent-text); text-decoration: underline; text-underline-offset: 3px; font: inherit; }
.callout-away { display: flex; align-items: center; gap: 16px; padding: 12px 12px 12px 16px; border-radius: 12px; background: var(--sunk); }
.callout-away .callout-line { flex: 1 1 auto; }
.callout-row { display: flex; align-items: baseline; gap: 12px; width: 100%; min-height: 40px; padding: 6px 0; border: 0; background: none; text-align: left; font-size: 14px; color: var(--text-3); }
.callout-row:hover .callout-row-text { color: var(--text-2); }
.callout-row-text { flex: 1 1 auto; min-width: 0; overflow-wrap: anywhere; }
.callout-suggest, .callout-angle { display: flex; flex-direction: column; gap: 8px; padding: 14px 16px 6px; border-radius: 12px; background: var(--surface); border: 0.5px solid var(--line); box-shadow: var(--shadow); }
.callout-head { display: block; padding: 0; border: 0; background: none; text-align: left; font-size: 13px; line-height: 1.4; color: var(--text-3); min-height: 24px; }
.callout-label { font-weight: 600; color: var(--accent-text); }
.callout-angle .callout-label { color: var(--text-2); }
.callout-text { margin: 0; font: 400 19px/1.45 var(--serif); color: var(--text); text-wrap: pretty; overflow-wrap: anywhere; }
.callout-actions { display: flex; gap: 2px; margin-left: -10px; }
.callout-actions .btn { height: 36px; border: 0; background: none; color: var(--text-2); }
.callout-actions .btn:hover { background: var(--hover); }
.callout-dismiss { margin-left: auto; color: var(--text-3) !important; }
.callout.folded { padding-bottom: 12px; box-shadow: none; }
.callout.folded .callout-text, .callout.folded .callout-actions { display: none; }
```

- [ ] **Step 5: Check it in the demo** (`/?demo=1&join=1`, then let it play):
  - "the stripe webhook bug" shows as a dotted term. Tapping it shows the gloss under the paragraph, and tapping again hides it.
  - Long-quote facts show as quiet gray rows that open the drawer.
  - The ask, point, counter and steelman plays show as cards, with only the newest open and older ones folded to their one-line label (tap to reopen).
  - Remind shows as a sentence, with an "at HH:MM" link that flashes the earlier line.
  - Copy copies, Dig in opens the drawer, and Dismiss removes the card and offers Undo.
  - Tap Catch me up → Full recap: the resulting catch-up shows as a sunk row with Read.
  - `j`/`k` move between callouts and terms.
  - Dark theme looks right.
  - No console errors.
- [ ] **Step 6: Commit**

```bash
git add -A web/static
git commit -m "ui: callouts inline: terms, earlier, cards with one open, quiet rows"
```

### Task 12.3: "You were away" row

**Files:**
- Create: `web/static/js/away.js`
- Modify: `web/static/js/app.js` (init), `web/static/js/beats.js` (expose `appendNote(el)`)

**Interfaces:**
- Consumes: `ctx.conv.onBottomChange`, `ctx.catchup.openPanel()`, `store.utterances`, `transport.now()`.
- Produces: `ctx.conv.appendNote(el)`, which schedules `appendToSpine(el)`. Away row: `div.callout.callout-away[data-away]`.

- [ ] **Step 1: `beats.js`.** Add to the returned object: `appendNote(el) { schedule(() => appendToSpine(el)); },`.

- [ ] **Step 2: `away.js`**

```js
// "You were away": the tab was hidden, or you read above the live end, for
// over two minutes while new lines came in. One row at the live end offers
// the catch-up card.

import { h } from "./dom.js";

const AWAY_MS = 2 * 60 * 1000;

export function initAway(ctx) {
  const { store, conv } = ctx;
  let since = null;
  let seenCount = 0;
  let row = null;

  function leave() {
    if (since != null) return;
    since = Date.now();
    seenCount = store.utterances.length;
  }

  function back() {
    if (since == null) return;
    const gone = Date.now() - since;
    const missed = store.utterances.length - seenCount;
    since = null;
    if (gone < AWAY_MS || missed <= 0) return;
    row?.remove();
    const mins = Math.max(1, Math.round(gone / 60000));
    const btn = h("button", { class: "btn btn-primary callout-focus", type: "button" }, "Catch up");
    btn.addEventListener("click", () => { row?.remove(); row = null; ctx.catchup.openPanel(); });
    row = h("div", { class: "callout callout-away", dataset: { away: "1" } },
      h("p", { class: "callout-line", text: `You missed ${mins} ${mins === 1 ? "minute" : "minutes"}.` }), btn);
    conv.appendNote(row);
  }

  document.addEventListener("visibilitychange", () => (document.hidden ? leave() : back()));
  conv.onBottomChange((atEnd) => (atEnd ? back() : leave()));
  store.on("reset", () => { row?.remove(); row = null; since = null; });
}
```

- [ ] **Step 3: Wire it.** In `app.js`: `import { initAway } from "./away.js";` and call `initAway(ctx);` after `ctx.catchup = initCatchup(ctx);`.
- [ ] **Step 4: Check it in the demo.** Temporarily set `AWAY_MS = 5000`. While the demo plays, switch to another preview tab for 6 s, then come back:
  - A sunk row reads "You missed 1 minute." at the live end.
  - Catch up opens the catch-up card and removes the row.
  - Scrolling up for 6 s and then tapping Live does the same.

  Revert `AWAY_MS` before committing.
- [ ] **Step 5: Commit**

```bash
git add web/static/js/away.js web/static/js/app.js web/static/js/beats.js
git commit -m "ui: you-were-away row after two minutes off the live end"
```

---

# PR 13 · Presence (`pr13-presence`, stacked on pr12)

### Task 13.1: Discord publishes speaking changes (backend)

**Files:**
- Modify: `src/sophist/integrations/discord_rpc.py:881-884`
- Test: `tests/test_discord_rpc.py` (new test)

**Interfaces:**
- Produces: a `discord.state` event on every `SPEAKING_START` and `SPEAKING_STOP`, with `members[].speaking` current.

- [ ] **Step 1: Write the failing test** (append to `tests/test_discord_rpc.py`):

```python
async def test_speaking_changes_publish_state(client: DiscordRPCClient, bus: EventBus) -> None:
    _member(client, "u1")
    q = await bus.open_queue([Topics.DISCORD_STATE])
    await client._dispatch_frame({"cmd": "DISPATCH", "evt": "SPEAKING_START", "data": {"user_id": "u1"}})
    await client._dispatch_frame({"cmd": "DISPATCH", "evt": "SPEAKING_STOP", "data": {"user_id": "u1"}})
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    assert [next(m["speaking"] for m in e.payload["members"] if m["user_id"] == "u1") for e in events] == [True, False]
```

  (`_member` is the existing helper at line 408. If `bus.open_queue` has a different name in `event_bus.py`, use the one `tests/test_fastlane.py` uses through `p._bus.open_queue`.)

- [ ] **Step 2: Run the test.** `uv run pytest tests/test_discord_rpc.py -q -k speaking_changes` fails: no events.
- [ ] **Step 3: Implement.** In `_dispatch_frame`:

```python
        elif evt == "SPEAKING_START":
            self._handle_speaking_start(data)
            await self._publish_state()
        elif evt == "SPEAKING_STOP":
            self._handle_speaking_stop(data)
            await self._publish_state()
```

- [ ] **Step 4: Run the tests.** `uv run pytest tests/test_discord_rpc.py -q` passes.
- [ ] **Step 5: Commit**

```bash
git switch -c pr13-presence
git add src/sophist/integrations/discord_rpc.py tests/test_discord_rpc.py
git commit -m "discord: publish state when someone starts or stops speaking"
```

### Task 13.2: Presence avatars and the speaking name

**Files:**
- Create: `web/static/js/logic/presence.js`, `web/tests/presence.test.js`
- Modify: `web/static/js/discord.js` (expose state, hide chip when connected), `web/static/js/topbar.js` (render presence), `web/static/index.html` (`#presence`), `web/static/js/app.js` (`ctx.speakingName`), `web/static/js/demo.js` (scripted Discord), `web/static/css/main.css`

**Interfaces:**
- Consumes: `discord.state` payload (`members[{user_id, username, display, speaking}]`), `store.utterances`, `store.speakerColor`, `store.speakerName`.
- Produces: `presenceFrom({ members, recent, max = 4 }) → { people: [{name, speaking}], listening: number | null }`; `speakingName(members) → string | null`; `ctx.discord.state()`; `ctx.speakingName()`.

- [ ] **Step 1: Write the failing tests**

`web/tests/presence.test.js`:
```js
import { test } from "node:test";
import assert from "node:assert/strict";
import { presenceFrom, speakingName } from "../static/js/logic/presence.js";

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
  assert.deepEqual(r.people, [{ name: "A", speaking: false }, { name: "B", speaking: false }]);
  assert.equal(r.listening, null);
});

test("speakingName picks the one speaking member", () => {
  assert.equal(speakingName(members), "PabloGFX");
  assert.equal(speakingName([]), null);
  assert.equal(speakingName(null), null);
  assert.equal(speakingName([{ display: "a", speaking: true }, { display: "b", speaking: true }]), null);
});
```

- [ ] **Step 2: Run it.** `node --test web/tests/presence.test.js` fails (module missing).
- [ ] **Step 3: Implement**

`web/static/js/logic/presence.js`:
```js
// Who is in the call, for the top bar: Discord members when connected,
// else the people heard recently. No DOM.

const nameOf = (m) => m.display || m.username || "";

export function presenceFrom({ members, recent = [], max = 4 }) {
  if (Array.isArray(members) && members.length) {
    const rank = new Map();
    recent.forEach((r, i) => rank.set(r.name, i));
    const list = members.map((m) => ({ name: nameOf(m), speaking: !!m.speaking })).filter((p) => p.name);
    list.sort((a, b) => (b.speaking - a.speaking) || ((rank.get(b.name) ?? -1) - (rank.get(a.name) ?? -1)));
    return { people: list.slice(0, max), listening: Math.max(0, list.length - max) };
  }
  const people = [];
  for (let i = recent.length - 1; i >= 0 && people.length < max; i--) {
    if (!people.some((p) => p.name === recent[i].name)) people.push({ name: recent[i].name, speaking: false });
  }
  return { people, listening: null };
}

// Only one speaker is unambiguous; overlapping speech names nobody.
export function speakingName(members) {
  const on = (Array.isArray(members) ? members : []).filter((m) => m.speaking);
  return on.length === 1 ? nameOf(on[0]) || null : null;
}
```

- [ ] **Step 4: Run it.** `node --test web/tests/` passes.

- [ ] **Step 5: Wire the UI.**
  - `index.html`: in the top bar, right after the `topbar-spacer` span, add `<div id="presence" class="presence" role="group" aria-label="In the call"></div>`.
  - `discord.js`: in `render()`, when `s.connected`, set `chip.hidden = true` (presence replaces the count) and skip the text/title branch. Add `state: () => state,` to the returned object. After `render()` in `handle`, call `ctx.store.emit("presence")`.
  - `app.js`: change `const discord = initDiscord(ctx);` to `ctx.discord = initDiscord(ctx);`, move it above `ctx.topbar = initTopbar(ctx);`, and update the `discord.handle` call to `ctx.discord.handle`. Add:

```js
  ctx.speakingName = () => speakingName(ctx.discord?.state()?.members);
```

    with `import { speakingName } from "./logic/presence.js";`.
  - `topbar.js`: add `import { presenceFrom } from "./logic/presence.js";` and:

```js
  const presenceEl = $("presence");
  const RECENT_MS = 10 * 60 * 1000;

  function colorFor(name) {
    for (let i = store.utterances.length - 1; i >= 0; i--) {
      const u = store.utterances[i];
      if (store.speakerName(u) === name) return { fg: store.speakerColor(u.speaker_label, u.is_user), label: u.speaker_label };
    }
    return null;
  }

  function renderPresence() {
    const now = transport.now();
    const recent = store.utterances
      .filter((u) => !u.is_user && now - tsMs(u.timestamp) < RECENT_MS)
      .map((u) => ({ name: store.speakerName(u) }));
    const d = ctx.discord?.state();
    const { people, listening } = presenceFrom({ members: d?.connected ? d.members : null, recent });
    const avatars = people.map((p) => {
      const c = colorFor(p.name);
      const el = h("span", { class: p.speaking ? "avatar speaking" : "avatar", title: p.speaking ? `${p.name} (talking)` : p.name, text: (p.name[0] || "?").toUpperCase() });
      if (c) {
        el.style.color = c.fg;
        el.style.background = c.fg.replace(/\)$/, "-tint)");
      }
      return el;
    });
    presenceEl.replaceChildren(
      h("span", { class: "avatars", "aria-hidden": "true" }, ...avatars),
      listening ? h("span", { class: "presence-more", text: `+${listening} listening` }) : null);
    presenceEl.setAttribute("aria-label", `In the call: ${people.map((p) => p.name + (p.speaking ? " (talking)" : "")).join(", ")}${listening ? `, ${listening} more listening` : ""}`);
    presenceEl.hidden = people.length === 0;
  }
  store.on("utterance", renderPresence);
  store.on("reset", renderPresence);
  store.on("speaker", renderPresence);
  store.on("presence", renderPresence);
```

    (`store.speakerColor` returns `var(--spk-N)`; replacing the closing paren gives `var(--spk-N-tint)`, and for the user `var(--spk-user-tint)`.)

- [ ] **Step 6: CSS**

```css
.presence { display: flex; align-items: center; gap: 10px; }
.avatars { display: flex; }
.avatar {
  width: 28px; height: 28px; margin-left: -6px; border-radius: 50%;
  display: inline-flex; align-items: center; justify-content: center;
  font-size: 12px; font-weight: 600; background: var(--sunk); color: var(--text-2);
  box-shadow: 0 0 0 2px var(--bg);
}
.avatar:first-child { margin-left: 0; }
.avatar.speaking { box-shadow: 0 0 0 2px var(--bg), 0 0 0 3.5px var(--accent); }
.presence-more { font-size: 14px; color: var(--text-3); }
@media (max-width: 600px) { .presence-more { display: none; } }
```

- [ ] **Step 7: Give the demo a scripted Discord** (behind `&discord=1`, so the no-Discord path stays the default). In `demo.js`:
  - Add to the URL-knob comment: `//             &discord=1         pretend Discord RPC is connected (presence, speaking names)`.
  - After `const stressN = …`, add:

```js
  const fakeDiscord = params.get("discord") === "1";
  const names = [...new Set(fx.timeline.filter((e) => e.topic === "transcript.utterance" && !e.data.is_user).map((e) => e.data.display_name))];
  const discordState = {
    enabled: true, connected: true, connecting: false, last_error: null, channel_name: "demo-voice",
    members: [...names, "Dana", "Eli", "Fox"].map((n, i) => ({ user_id: `d${i}`, username: n.toLowerCase(), display: n, speaking: false, mute: false, deaf: false })),
  };
  function setSpeaking(name) {
    if (!fakeDiscord) return;
    for (const m of discordState.members) m.speaking = m.display === name;
    emit("discord.state", clone(discordState));
  }
```

  - In `fire(ev, t, silent)`, before `if (!silent) emit(ev.topic, d);`, add:

```js
    if (!silent && ev.topic === "transcript.partial" && !d.is_user) {
      const next = fx.timeline.slice(idx).find((e) => e.topic === "transcript.utterance" && !e.data.is_user);
      if (next) setSpeaking(next.data.display_name);
    }
```

    After the emit, add `if (!silent && ev.topic === "transcript.utterance" && !d.is_user) setSpeaking(null);`.
  - In `get`, add the case `"/api/discord/state"`, returning `fakeDiscord ? clone(discordState) : { enabled: false }`.

- [ ] **Step 8: Check it in the demo.**
  - On `/?demo=1&join=1`: avatars for Alice and Bob in their speaker tints, and no "+N listening".
  - On `/?demo=1&join=1&discord=1`:
    - Up to four avatars, then "+1 listening".
    - While a partial streams, the speaker's avatar has the clay ring and moves first.
    - A new speaker's pending live turn shows their name instead of "…".
  - Rename Alice in the dev console's Speakers tab: the avatar's title updates.
  - The Discord chip is hidden while connected.
- [ ] **Step 9: Commit**

```bash
git add -A web/static
git commit -m "ui: who's here: avatars with a ring on whoever is talking"
```

### Task 13.3: Manual checklist and docs

**Files:**
- Modify: `docs/manual-testing.md`, `CLAUDE.md` (the "Current state" paragraph)

- [ ] **Step 1: Manual checklist.** Add a "Hangout view" section to `docs/manual-testing.md` with these checks, to run with the real backend on a Discord call **when the user is not on a call they care about**:
  1. Recap fills within ~15 s. A question left unanswered shows under "Still open".
  2. Live words appear in the speaker's turn with a caret and turn final in place.
  3. Avatars show the channel, and the speaker gets the ring. A new speaker's pending turn shows their name, not "…".
  4. Scroll up 30 s: nothing moves under you. "N new · Live" returns you.
  5. Light, dark and system themes all look right.
  6. Short wikipedia facts are dotted terms, and at most one "You could…" card is open.
- [ ] **Step 2: `CLAUDE.md`.** At the end of the "Current state" section, add: "UI is the hangout view (transcript first); see `docs/superpowers/specs/2026-09-29-hangout-view-design.md`." Leave the rest alone.
- [ ] **Step 3: Run everything.** `node --test web/tests/` and `uv run pytest -q` both pass.
- [ ] **Step 4: Commit**

```bash
git add docs/manual-testing.md CLAUDE.md
git commit -m "docs: hangout view checklist and current state"
```
