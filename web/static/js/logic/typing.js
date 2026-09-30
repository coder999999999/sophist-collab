// Word-by-word reveal of live partials. No DOM, no timers: the typer holds
// a target (the latest partial, as words) and how many of them are shown.
// Each new partial keeps the shown words that still match and queues the
// rest, so a longer partial types on and a revision re-types from the word
// that changed. Case and punctuation differences are not revisions: the
// newer spelling replaces the shown word in place. Unit-tested (web/tests).

const MIN_WORD_MS = 35;
const MAX_WORD_MS = 110;
// Fraction of the tick interval to spend typing, so the queue is drained
// just before the next partial lands.
const BUDGET_FRACTION = 0.8;

export function createTyper() {
  return { target: [], shown: 0 };
}

function words(text) {
  return String(text || "").trim().split(/\s+/).filter(Boolean);
}

function norm(word) {
  return word.toLowerCase().replace(/^[^\p{L}\p{N}]+|[^\p{L}\p{N}]+$/gu, "");
}

function commonPrefix(a, b) {
  const n = Math.min(a.length, b.length);
  let i = 0;
  while (i < n && norm(a[i]) === norm(b[i])) i += 1;
  return i;
}

export function retarget(t, text) {
  const next = words(text);
  t.shown = Math.min(t.shown, commonPrefix(t.target, next));
  t.target = next;
  return t;
}

export function advance(t) {
  if (t.shown >= t.target.length) return false;
  t.shown += 1;
  return true;
}

export function shownText(t) {
  return t.target.slice(0, t.shown).join(" ");
}

export function wordDelay(queued, budgetMs) {
  if (queued <= 0) return MIN_WORD_MS;
  const ms = Math.round((budgetMs * BUDGET_FRACTION) / queued);
  return Math.max(MIN_WORD_MS, Math.min(MAX_WORD_MS, ms));
}
