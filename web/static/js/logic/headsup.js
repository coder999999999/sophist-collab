// The message the user can paste into the call chat before they start
// listening. It must stay true: what's transcribed, where it's kept, and
// where transcript text goes when a cloud lane is on.

// `saved` / `days`: Settings → Privacy (is the transcript kept, for how
// long; days 0 = until deleted).
export function headsUpMessage(cloudLabels = [], { saved = true, days = null } = {}) {
  const kept = !saved ? "keeps no audio or transcript"
    : days > 0 ? `keeps the transcript for ${days} ${days === 1 ? "day" : "days"}, no audio`
    : "keeps the transcript, no audio";
  const where = cloudLabels.length
    ? `Text goes to ${joinAnd(cloudLabels)} for the notes.`
    : "Nothing leaves my PC.";
  return (
    "FYI, I've got an AI note-taker running (Sophist Collab). " +
    `It transcribes on my PC and ${kept}. ${where} ` +
    "Just say if you'd rather I didn't."
  );
}

function joinAnd(items) {
  const unique = [...new Set(items)];
  return unique.length <= 1 ? unique.join("") : `${unique.slice(0, -1).join(", ")} and ${unique.at(-1)}`;
}
