// Live prizes, with no DOM: each prize's label, colour and hover text, how
// a person's prizes read as one tag, and who wears the crown.
// Payload: docs/sidekick-contract.md § "Session wrap".

import { TITLES, receipt } from "./wrap.js";

// Each prize gets its own tint from the speaker palette (light + dark), so
// two prizes side by side read as different things at a glance.
export const PRIZE_COLORS = {
  best_question: "var(--spk-5)",
  most_words: "var(--spk-0)",
  longest_turn: "var(--spk-4)",
  topic_starter: "var(--spk-2)",
  most_questions: "var(--spk-1)",
  sparked_lookups: "var(--spk-2)",
  icebreaker: "var(--spk-3)",
  numbers: "var(--spk-4)",
  actually: "var(--spk-1)",
};

// The tag's words. Also the list of prizes shown live (last_word and
// line_picked_up only make sense at the end).
export const PRIZE_LABELS = {
  best_question: "Best question",
  most_words: "Most words",
  longest_turn: "Longest turn",
  topic_starter: "Topic starter",
  most_questions: "Most questions",
  sparked_lookups: "Lookup magnet",
  icebreaker: "Icebreaker",
  numbers: "Numbers person",
  actually: "Actually",
};

// Running counts can still change hands, so they read "so far".
const SO_FAR = new Set(["most_words", "most_questions", "topic_starter", "sparked_lookups", "numbers", "actually"]);

export function prizeTip(p, topics = 0) {
  const title = TITLES[p.kind] || p.kind;
  const r = receipt(p, topics);
  return `${title}${SO_FAR.has(p.kind) ? " so far" : ""}${r ? ` · ${r}` : ""}`;
}

// The live prizes grouped by holder, each group in PRIZE_LABELS order.
export function prizesByHolder(payload) {
  const order = Object.keys(PRIZE_LABELS);
  const groups = new Map();
  for (const p of payload?.prizes || []) {
    if (!PRIZE_LABELS[p.kind] || !p.key) continue;
    if (!groups.has(p.key)) groups.set(p.key, []);
    groups.get(p.key).push(p);
  }
  for (const g of groups.values()) g.sort((a, b) => order.indexOf(a.kind) - order.indexOf(b.kind));
  return groups;
}

// One tag per person: the prize's name, or "3 prizes" when they hold
// several, except that a prize just won shows its own name for a while.
export function tagFor(group, justWon = null) {
  const kind = group.some((p) => p.kind === justWon) ? justWon : group.length === 1 ? group[0].kind : null;
  return kind
    ? { text: PRIZE_LABELS[kind], color: PRIZE_COLORS[kind] }
    : { text: `${group.length} prizes`, color: "var(--spk-5)" };
}

// The crown goes to whoever strictly holds the most prizes, two or more.
// On a tie the current wearer keeps it, so it doesn't flicker.
export const CROWN_MIN = 2;
export function crownHolder(groups, current = null) {
  let best = 0;
  let leaders = [];
  for (const [key, g] of groups) {
    if (g.length > best) { best = g.length; leaders = [key]; }
    else if (g.length === best) leaders.push(key);
  }
  if (best < CROWN_MIN) return null;
  if (leaders.length === 1) return leaders[0];
  return leaders.includes(current) ? current : null;
}

const COLORS = ["var(--accent)", "var(--spk-0)", "var(--spk-1)", "var(--spk-3)", "var(--spk-5)", "var(--text-2)"];

// The burst: n bits flung 36-90 px out, biased upward (CSS adds a fall).
export function confettiBits(n = 36, rand = Math.random) {
  return Array.from({ length: n }, (_, i) => {
    const a = rand() * Math.PI * 2;
    const d = 36 + rand() * 54;
    return {
      x: Math.round(Math.cos(a) * d),
      y: Math.round(Math.sin(a) * d - 20),
      r: Math.round(rand() * 360),
      color: COLORS[i % COLORS.length],
    };
  });
}
