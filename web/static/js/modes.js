// Conversation modes as the UI shows them: label, emoji, one-line hint, and
// which mode is in effect (the user's override beats detection).

export const MODE_LABEL = {
  unknown: "detecting",
  casual: "casual",
  debate: "debate",
  interview_candidate: "interview · you answer",
  interview_interviewer: "interview · you ask",
  meeting: "meeting",
  support: "support",
};

export const MODE_WORDS = {
  unknown: "Listening",
  casual: "Casual hangout",
  debate: "Debate",
  interview_candidate: "Interview, you answering",
  interview_interviewer: "Interview, you asking",
  meeting: "Meeting",
  support: "Support call",
};

export const MODE_EMOJI = {
  unknown: "👂",
  casual: "☕",
  debate: "🥊",
  interview_candidate: "🎯",
  interview_interviewer: "🔍",
  meeting: "📋",
  support: "🛟",
};

export const MODE_HINT = {
  casual: "Banter. Very quiet; only names and references.",
  debate: "Claims and rebuttals. Evidence, counters, steelman.",
  interview_candidate: "You're answering. Scaffolds and questions to ask.",
  interview_interviewer: "You're asking. Follow-ups and inconsistencies.",
  meeting: "Agenda, decisions, tickets, names.",
  support: "Customer or account talk. Account facts, next steps.",
};

// Play kinds each register emphasizes (mirrors collab/modes.py plus the
// deep-lane kinds that fit). Others still show, just without the accent.
export const MODE_KINDS = {
  unknown: [],
  casual: ["fact", "remind"],
  debate: ["fact", "check", "counter", "steelman", "point", "ask"],
  interview_candidate: ["scaffold", "ask", "fact"],
  interview_interviewer: ["ask", "remind", "point"],
  meeting: ["fact", "remind", "ask", "point", "check"],
  support: ["fact", "remind", "ask"],
};

// Tone: how the room is talking. Detected each round like mode; the user
// can pin one from the tone chip (goal.tone_override). Four only.
export const TONES = ["straight", "playful", "dry", "sharp"];
export const DEFAULT_TONE = "straight";

export const TONE_LABEL = {
  straight: "straight",
  playful: "playful",
  dry: "dry",
  sharp: "sharp",
};

export const TONE_HINT = {
  straight: "Plain and helpful. No jokes, no edge.",
  playful: "Light, teasing, riffing along.",
  dry: "Deadpan. A little sarcastic.",
  sharp: "Pointed and direct. No cushioning.",
};

export function effectiveTone(store) {
  const override = store.goal?.tone_override || null;
  const t = store.topic;
  if (override) return { tone: override, manual: true, conf: 1 };
  if (t?.tone_source === "user" && t.tone) return { tone: t.tone, manual: true, conf: 1 };
  return { tone: t?.tone || DEFAULT_TONE, manual: false, conf: t?.tone_confidence ?? 0 };
}

export function effectiveMode(store) {
  const override = store.goal?.mode_override || null;
  const t = store.topic;
  if (override) return { mode: override, manual: true, conf: 1 };
  if (t?.mode_source === "user") return { mode: t.mode, manual: true, conf: 1 };
  return { mode: t?.mode || "unknown", manual: false, conf: t?.mode_confidence ?? 0 };
}
