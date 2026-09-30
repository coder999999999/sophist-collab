// Word-by-word reveal of live partials. No DOM, no timers: the typer holds
// a target (the words we are willing to show) and how many are shown.
//
// Partials come from re-decoding the whole in-progress buffer every tick,
// so early words flip-flop ("so it's fine" / "so it's not literally"). A
// word therefore joins the target only when two consecutive partials agree
// on it (local agreement, as in streaming ASR). One tick of latency, almost
// no thrash. Each new target keeps the shown words that still match and
// queues the rest; an agreed revision re-types from the word that changed.
// Case and punctuation differences are not revisions: the newer spelling
// replaces the shown word in place. The final utterance skips agreement.
// Unit-tested (web/tests).

// Pace words the way they were spoken (~2-3 words/s), not the way a
// terminal prints. The queue is spread over the whole tick interval, so a
// single new word waits and a burst after skipped ticks catches up at the
// floor. Never faster than speech itself, never so slow the line stalls.
// (250-450 ms with strict spacing was tried 2026-09-29 and felt too slow.)
const MIN_WORD_MS = 120;
const MAX_WORD_MS = 300;

export function createTyper() {
  return { target: [], shown: 0, last: [] };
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

export function retarget(t, text, final = false) {
  const next = words(text);
  let agreed;
  if (final || !next.length) {
    agreed = next;
    t.last = [];
  } else {
    agreed = next.slice(0, commonPrefix(t.last, next));
    t.last = next;
  }
  t.shown = Math.min(t.shown, commonPrefix(t.target, agreed));
  t.target = agreed;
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
  const ms = Math.round(budgetMs / queued);
  return Math.max(MIN_WORD_MS, Math.min(MAX_WORD_MS, ms));
}
