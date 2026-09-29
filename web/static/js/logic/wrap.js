// The "That's a wrap" card's words, with no DOM: highlight titles, receipts,
// the friendly-disagreement line, and the copy-as-text version. Payload:
// `collab.wrap` in docs/sidekick-contract.md.

import { minutesWords } from "./recap.js";

export const WRAP_KEY = "sophist.wrapHighlights";

export const TITLES = {
  line_picked_up: "The line everyone picked up",
  best_question: "Best question",
  most_words: "Most words",
  longest_turn: "Longest turn",
  topic_starter: "Started the most topics",
  most_questions: "Most questions",
  sparked_lookups: "Sparked the most lookups",
  icebreaker: "Icebreaker",
  numbers: "Numbers person",
  actually: "Most “actually”",
  last_word: "Last word",
};

const SOURCES = { wikipedia: "Wikipedia", web: "the web", notes: "your notes" };

const n = (x) => Math.round(Number(x) || 0).toLocaleString("en-US");
const plural = (x, one, many = `${one}s`) => `${n(x)} ${Math.round(x) === 1 ? one : many}`;

export function wordFlavor(words) {
  if (words < 1000) return "about a long email";
  if (words < 2500) return "about a blog post";
  if (words < 6000) return "about a short story";
  if (words < 12000) return "about a magazine feature";
  return "about a novella chapter";
}

function minutesOf(seconds) {
  return Math.max(1, Math.round(seconds / 60));
}

export function receipt(h, topics = 0) {
  const v = Number(h.value) || 0;
  const s = Number.isFinite(h.seconds) ? h.seconds : null;
  switch (h.kind) {
    case "line_picked_up":
      return `others came back to it ${plural(v, "time")}`;
    case "best_question":
      return s != null && s >= 60 ? `got ${minutesOf(s)} min of answers` : `got ${plural(v, "word")} of answers`;
    case "most_words":
      return `${plural(v, "word")}, ${wordFlavor(v)}`;
    case "longest_turn":
      return s != null && s >= 60 ? `talked for about ${minutesOf(s)} min straight` : `${plural(v, "word")} in one go`;
    case "topic_starter":
      return topics > v ? `kicked off ${n(v)} of ${n(topics)} topics` : `kicked off ${plural(v, "topic")}`;
    case "most_questions":
      return `asked ${plural(v, "question")}`;
    case "sparked_lookups":
      return `sent us looking things up ${plural(v, "time")}`;
    case "icebreaker":
      return v >= 120 ? `broke a ${minutesOf(v)}-minute silence` : `broke a ${n(v)}-second silence`;
    case "numbers":
      return `dropped ${plural(v, "number")}`;
    case "actually":
      return `said “actually” ${plural(v, "time")}`;
    default:
      return "";
  }
}

export function dayWord(iso) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "This session";
  const hr = d.getHours();
  if (hr < 5 || hr >= 18) return "Tonight";
  return hr < 12 ? "This morning" : "This afternoon";
}

function topicPhrase(topic) {
  const t = String(topic || "").trim();
  if (!t) return "";
  // "Pineapple on pizza" → "pineapple on pizza"; keep "NASA", "Atlas".
  return /^[A-Z][a-z]/.test(t) ? t[0].toLowerCase() + t.slice(1) : t;
}

// helpers: nameOf(who) → display name, colorOf(who) → {color, tint},
// clock(iso) → "20:41" or "".
export function wrapModel(wrap, { nameOf, colorOf, clock }) {
  if (!wrap || !Array.isArray(wrap.highlights) || !wrap.highlights.length) return null;
  const topics = Number(wrap.topics) || 0;
  const meta = [
    dayWord(wrap.session_ended || wrap.session_started),
    minutesWords((Number(wrap.duration_s) || 0) * 1000),
    topics ? plural(topics, "topic") : null,
  ].filter(Boolean).join(" · ");

  const rows = wrap.highlights
    .filter((h) => TITLES[h.kind])
    .map((h) => {
      const name = nameOf(h) || "Someone";
      const quote = typeof h.quote === "string" && h.quote.trim() ? h.quote.trim() : null;
      const bits = [];
      if (quote && h.kind === "line_picked_up" && h.ts) bits.push(clock(h.ts));
      const r = receipt(h, topics);
      if (r) bits.push(r);
      return {
        kind: h.kind,
        name,
        initial: (name.match(/\p{L}|\p{N}/u) || ["?"])[0].toUpperCase(),
        ...colorOf(h),
        title: TITLES[h.kind],
        quote,
        receipt: bits.filter(Boolean).join(" · "),
      };
    });

  let disagreement = null;
  const d = wrap.disagreement;
  if (d && d.a && d.b && d.turns) {
    const about = topicPhrase(d.topic);
    const title = `${nameOf(d.a)} and ${nameOf(d.b)} went back and forth ${plural(d.turns, "time")}${about ? ` about ${about}` : ""}.`;
    const lines = [];
    if (d.good_sport?.count) lines.push(`${nameOf(d.good_sport)} said “${d.good_sport.phrase}” ${plural(d.good_sport.count, "time")}.`);
    if (d.receipts) lines.push(`${nameOf(d.receipts)} brought receipts from ${SOURCES[d.receipts.source] || d.receipts.source}.`);
    if (d.peacemaker) lines.push(`${nameOf(d.peacemaker)} changed the subject.`);
    lines.push("Called a draw.");
    disagreement = { title, detail: lines.join(" ") };
  }

  return { meta, rows, disagreement, pending: wrap.complete === false };
}

export function wrapText(model) {
  if (!model) return "";
  const out = [`That's a wrap · ${model.meta}`];
  for (const r of model.rows) {
    const quote = r.quote ? ` “${r.quote}”` : "";
    const rec = r.receipt ? ` (${r.receipt})` : "";
    out.push(`${r.name}: ${r.title}${quote ? ":" : ""}${quote}${rec}`);
  }
  if (model.disagreement) out.push(`Friendly disagreement: ${model.disagreement.title} ${model.disagreement.detail}`);
  return out.join("\n");
}
