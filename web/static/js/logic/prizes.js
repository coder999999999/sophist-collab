// Live prizes, with no DOM: which icon each prize uses, its hover text, and
// what to do when a `collab.prizes` event lands (keep, move with confetti,
// or drop). Payload: docs/sidekick-contract.md § "Session wrap".

import { TITLES, receipt } from "./wrap.js";

export const PRIZE_ICONS = {
  best_question: "trophy",
  most_words: "messages",
  longest_turn: "mic",
  topic_starter: "flag",
  most_questions: "question",
  sparked_lookups: "sparkles",
  icebreaker: "snowflake",
  numbers: "hash",
  actually: "quote",
};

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

// The chip's label: shown for a while after the prize is won, then again
// on hover or focus.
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

// current: Map kind → holder key already on screen. Returns the prizes to
// place (new holder, celebrate if the server says it just changed hands),
// the ones to update in place, and the kinds to remove.
export function prizePlan(current, payload) {
  const prizes = (payload?.prizes || []).filter((p) => PRIZE_ICONS[p.kind] && p.key);
  const changed = new Set(payload?.changed || []);
  const place = [];
  const update = [];
  for (const p of prizes) {
    if (current.get(p.kind) === p.key) update.push(p);
    else place.push({ prize: p, celebrate: changed.has(p.kind) });
  }
  const live = new Set(prizes.map((p) => p.kind));
  const drop = [...current.keys()].filter((k) => !live.has(k));
  return { place, update, drop };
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
