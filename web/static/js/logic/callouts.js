// How each play shows up next to the line that caused it (spec §5), with
// no DOM. Quietest first: term, earlier, quiet row; then suggest/angle
// "say it" cards (one open at a time); away for catch-ups; thread =
// answers, shown under their parent card.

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

// Older brains prefixed every play with "You could ask …"; a sayable line
// has no preamble. Strip it so either reads as something you'd say.
const LEAD = /^you could (?:ask|say|mention|add|counter|note|point out|suggest|remind them|try)\b[:,]?\s*(?:that\s+)?/i;

export function stripYouCould(title) {
  const t = String(title || "").trim();
  const rest = t.replace(LEAD, "");
  return rest === t ? t : rest.charAt(0).toUpperCase() + rest.slice(1);
}

// The line to say, as it should be read aloud.
export function sayText(play) {
  return stripYouCould(play?.title);
}

// Short label above a say card: who to say it to, or what move it makes.
export function sayLabel(play, anchorName) {
  const other = anchorName && anchorName !== "You" ? anchorName : "";
  switch (play?.kind) {
    case "ask": return other ? `Ask ${other}` : "Try asking";
    case "counter": return other ? `Push back on ${other}` : "Push back";
    case "steelman": return "Sharpen it";
    case "scaffold": return "Ways in";
    case "check": return "Worth a check";
    default: return "Try this";
  }
}

// A scaffold with no quote came from chiming in on the topic, not on a line:
// it sits under the latest line but isn't about that speaker.
export function isTopicScaffold(play) {
  return play?.kind === "scaffold" && !String(play.quote || "").trim();
}

// A say card's one-line reason: the body when it is a single short line.
// Multi-line bodies (scaffold bullets, old-style explanations) are not a why.
export function sayWhy(play) {
  const body = String(play?.body || "").trim();
  if (!body || body.includes("\n") || body.length > 120) return "";
  return body;
}

// Body text as lines: {numbered, lines}. Bullet and number markers are dropped.
export function splitLines(text) {
  const lines = String(text || "").split("\n").map((l) => l.trim()).filter(Boolean);
  const numbered = lines.length > 1 && lines.every((l) => /^\d+[.)]\s/.test(l));
  return { numbered, lines: lines.map((l) => l.replace(/^(?:\d+[.)]|[-•])\s*/, "")) };
}

// The follow-up question "Riff" sends: same point, a different way to say it.
export const RIFF_PROMPT = "Give me another way to say this: same point, different angle, under 25 words, first person.";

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

// The 15 s stale sweep only folds a card the app opened, never one you did.
export function shouldAutoFold({ id, stale, userOpened }) {
  return !!id && stale && !userOpened;
}

// "Another": the next older card of the same look, wrapping to the newest.
export function nextCard(cards, currentId) {
  const cur = cards.find((c) => c.id === currentId);
  if (!cur) return null;
  const same = cards.filter((c) => c.look === cur.look && !c.dismissed && c.id !== currentId);
  if (!same.length) return null;
  const i = cards.indexOf(cur);
  const older = same.filter((c) => cards.indexOf(c) < i);
  return (older.length ? older[older.length - 1] : same[same.length - 1]).id;
}
