// The message the user can paste into the call chat before they start
// listening. It must stay true: what's transcribed, where it's kept, and
// where transcript text goes when a cloud lane is on.

// `saved` / `days`: Settings → Privacy (is the transcript kept, for how
// long; days 0 = until deleted).
export function headsUpMessage(cloudLabels = [], { saved = true, days = null } = {}) {
  const where = cloudLabels.length
    ? ` Transcript text (not audio) is also sent to ${joinAnd(cloudLabels)} for the AI notes.`
    : " Nothing leaves my machine.";
  const kept = !saved ? "Nothing is saved, transcript or audio."
    : days > 0 ? `Transcripts are saved there for ${days} ${days === 1 ? "day" : "days"}; audio isn't.`
    : "Transcripts are saved there; audio isn't.";
  return (
    "Heads up: I'm running Sophist Collab, a note-taking tool that transcribes this call on my PC. " +
    `${kept}${where} ` +
    "Say so if you'd rather I didn't, and I'll turn it off."
  );
}

function joinAnd(items) {
  const unique = [...new Set(items)];
  return unique.length <= 1 ? unique.join("") : `${unique.slice(0, -1).join(", ")} and ${unique.at(-1)}`;
}
