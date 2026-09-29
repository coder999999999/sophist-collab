// The message the user can paste into the call chat before they start
// listening. It must stay true: what's transcribed, where it's kept, and
// where transcript text goes when a cloud lane is on.

export function headsUpMessage(cloudLabels = []) {
  const where = cloudLabels.length
    ? ` Transcript text (not audio) is also sent to ${joinAnd(cloudLabels)} for the AI notes.`
    : " Nothing leaves my machine.";
  return (
    "Heads up: I'm running Sophist Collab, a note-taking tool that transcribes this call on my PC. " +
    `Transcripts are saved there; audio isn't.${where} ` +
    "Say so if you'd rather I didn't, and I'll turn it off."
  );
}

function joinAnd(items) {
  const unique = [...new Set(items)];
  return unique.length <= 1 ? unique.join("") : `${unique.slice(0, -1).join(", ")} and ${unique.at(-1)}`;
}
