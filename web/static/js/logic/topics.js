// The session's topic lines, oldest first, with no DOM. Mirrors
// BrainState.record_topic on the server: every round republishes the
// topic, but only a beat break with new text is a new subject. New text
// without a beat break is the opening draft being corrected, so it
// rewrites the last entry and keeps its start time.

export const TOPIC_HISTORY = 50;

// → { history, change } where change is "none" | "new" | "reword".
export function pushTopic(history, payload) {
  const list = Array.isArray(history) ? history : [];
  const text = typeof payload?.topic === "string" ? payload.topic : "";
  if (!text) return { history: list, change: "none" };
  const last = list[list.length - 1];
  if (last && last.topic === text) return { history: list, change: "none" };
  if (last && !payload.beat_break) {
    return { history: [...list.slice(0, -1), { ...last, topic: text }], change: "reword" };
  }
  const entry = {
    topic: text,
    ts: payload.ts ?? null,
    anchor_utterance_id: payload.anchor_utterance_id ?? null,
    beat_break: !!payload.beat_break,
  };
  return { history: [...list, entry].slice(-TOPIC_HISTORY), change: last ? "new" : "none" };
}

// A server list wins; an older backend without one starts from the
// current topic alone.
export function historyFromSnapshot(topics, topic) {
  if (Array.isArray(topics)) return topics.filter((t) => t && typeof t.topic === "string" && t.topic).slice(-TOPIC_HISTORY);
  return pushTopic([], topic).history;
}

// The subject before the current one, or null.
export function previousTopic(history) {
  return Array.isArray(history) && history.length > 1 ? history[history.length - 2] : null;
}
