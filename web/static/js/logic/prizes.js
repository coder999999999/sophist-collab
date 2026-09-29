// Live prizes, with no DOM: which icon each prize uses, its hover text, and
// what to do when a `collab.prizes` event lands (keep, move with confetti,
// or drop). Payload: docs/sidekick-contract.md § "Session wrap".

import { TITLES, receipt } from "./wrap.js";

export const PRIZE_ICONS = {
  best_question: "trophy",
  most_words: "message",
  longest_turn: "mic",
  topic_starter: "flag",
  most_questions: "question",
  sparked_lookups: "search",
  icebreaker: "snowflake",
  numbers: "hash",
  actually: "quote",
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

// A tiny burst: n bits flung 12-30 px out, biased upward.
export function confettiBits(n = 12, rand = Math.random) {
  return Array.from({ length: n }, (_, i) => {
    const a = rand() * Math.PI * 2;
    const d = 12 + rand() * 18;
    return {
      x: Math.round(Math.cos(a) * d),
      y: Math.round(Math.sin(a) * d - 6),
      r: Math.round(rand() * 360),
      color: COLORS[i % COLORS.length],
    };
  });
}
