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
