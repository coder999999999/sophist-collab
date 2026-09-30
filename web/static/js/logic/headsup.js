// The message the user can paste into the call chat before they start
// listening. It must stay true: what's transcribed, where it's kept, and
// where transcript text goes when a cloud lane is on, and whether audio clips
// are kept (`recording.audio`, for testing speech recognition).

export function headsUpMessage(cloudLabels = [], recording = null) {
  const where = cloudLabels.length
    ? ` Transcript text (not audio) is also sent to ${joinAnd(cloudLabels)} for the AI notes.`
    : " Nothing leaves my machine.";
  return (
    "Heads up: I'm running Sophist Collab, a note-taking tool that transcribes this call on my PC. " +
    `${saved(recording)}${where} ` +
    "Say so if you'd rather I didn't, and I'll turn it off."
  );
}

function saved(recording) {
  if (!recording?.audio) return "Transcripts are saved there; audio isn't.";
  const days = recording.retention_days > 0 ? `for ${recording.retention_days} days` : "until I delete it";
  return `Transcripts and audio clips are saved there (the audio to test speech recognition, kept ${days}).`;
}

function joinAnd(items) {
  const unique = [...new Set(items)];
  return unique.length <= 1 ? unique.join("") : `${unique.slice(0, -1).join(", ")} and ${unique.at(-1)}`;
}
