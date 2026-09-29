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
