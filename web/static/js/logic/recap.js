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
    return m
      ? { who: resolveWho(m[1].trim()) || m[1].trim(), text: resolvePseudonyms(m[2], resolveWho) }
      : { who: "", text: resolvePseudonyms(g, resolveWho) };
  });
  const oq = typeof t.open_question === "string" && t.open_question.trim() ? resolvePseudonyms(t.open_question.trim(), resolveWho) : null;
  return { topic: resolvePseudonyms(t.topic, resolveWho), bullets, openQuestion: oq };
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
