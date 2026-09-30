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

export const PARTIAL_JOIN_MS = 20000;

// Settings switch: live words go in their own strip under the transcript
// instead of into a guessed speaker's turn. On by default while we try it.
export const LIVE_STRIP_KEY = "sophist.liveStrip";

// `roster` is true when a Discord member list is available: then only an
// unambiguous speaking flag may continue someone's turn, because a partial
// carries no speaker of its own and a wrong guess puts words in the wrong
// mouth. Without a roster the recency rule is all there is. With `strip`
// nothing is guessed at all: one loopback buffer can hold two people, so
// the words wait in the live strip until the attributed final lands.
export function partialPlacement({ stream, isUser, speaking, roster = false, strip = false, last, now }) {
  if (strip) return "strip";
  if (!last || last.closed) return "pending";
  if (last.source !== stream || last.isUser !== !!isUser) return "pending";
  if (!Number.isFinite(last.lastTs) || now - last.lastTs > PARTIAL_JOIN_MS) return "pending";
  if (speaking && speaking !== last.name) return "pending";
  if (roster && !isUser && !speaking) return "pending";
  return "append";
}
