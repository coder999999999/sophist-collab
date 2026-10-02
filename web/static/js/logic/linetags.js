// Line tags: a small word after a transcript line that is clearly a joke,
// sarcastic, or (at "all") clearly carries a feeling. Pure, so
// web/tests/linetags.test.js can cover it; js/linetags.js draws it.
// Spec: docs/superpowers/specs/2026-10-02-line-tags-design.md.

export const LEVELS = ["off", "fun", "all"];
export const FUN_TAGS = ["joking", "sarcastic"];
export const FEELING_TAGS = ["excited", "worried", "frustrated", "unsure"];

export const LEVEL_OPTIONS = [
  ["off", "Off"],
  ["fun", "Funny and sarcasm"],
  ["all", "Emotions"],
];

export const LEVEL_HINT = {
  off: "No tags on lines.",
  fun: "Marks lines that are clearly a joke or sarcastic. Most lines stay bare.",
  all: "Also marks clear feelings: excited, worried, frustrated, unsure.",
};

export function normalizeLevel(level) {
  return LEVELS.includes(level) ? level : "off";
}

export function allowedTags(level) {
  if (level === "fun") return FUN_TAGS;
  if (level === "all") return [...FUN_TAGS, ...FEELING_TAGS];
  return [];
}

export function isFunTag(tag) {
  return FUN_TAGS.includes(tag);
}

// The state the UI keeps: whether the feature exists, the level, and every
// tag this session by utterance id.
export function emptyState() {
  return { enabled: false, level: "off", byId: new Map() };
}

export function fromSnapshot(snap) {
  const state = { enabled: snap?.enabled === true, level: normalizeLevel(snap?.level), byId: new Map() };
  for (const t of Array.isArray(snap?.tags) ? snap.tags : []) addTag(state.byId, t);
  return state;
}

// A `collab.line_tags` event: maybe a new level, maybe new tags. Returns the
// ids that are new, so only those fade in.
export function applyEvent(state, payload) {
  if (payload?.level) state.level = normalizeLevel(payload.level);
  const added = [];
  for (const t of Array.isArray(payload?.tags) ? payload.tags : []) {
    if (addTag(state.byId, t)) added.push(t.utterance_id);
  }
  return added;
}

function addTag(byId, t) {
  if (!t || typeof t.utterance_id !== "string" || typeof t.tag !== "string") return false;
  const fresh = !byId.has(t.utterance_id);
  byId.set(t.utterance_id, { utterance_id: t.utterance_id, tag: t.tag, quote: String(t.quote || "") });
  return fresh;
}

// Tags to draw now: the level is applied here too, so stepping down from
// "all" to "fun" hides feelings at once.
export function visibleTags(state) {
  const out = new Map();
  if (!state?.enabled) return out;
  const allowed = allowedTags(state.level);
  for (const [id, t] of state.byId) if (allowed.includes(t.tag)) out.set(id, t);
  return out;
}

export function tagTip(t) {
  return t.quote ? `Tagged ${t.tag} for “${t.quote}”` : `Tagged ${t.tag}`;
}
