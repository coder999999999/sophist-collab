// What the top-bar Start/Stop button says. The visible label and the
// accessible name come from one place so they can't disagree. While a start
// or stop request is in flight (starting can take seconds while models
// load), the button says so instead of showing the action it will offer next.
// `pending` is "start" | "stop" | null; the capture.state event usually lands
// before the request returns, so the direction can't be read off `listening`.

export function startButtonState({ listening = false, pending = null, reconnecting = false } = {}) {
  const live = listening && !reconnecting;
  if (reconnecting) return { label: "Reconnecting…", aria: "Reconnecting to Sophist", disabled: true, live };
  if (pending === "start") return { label: "Starting…", aria: "Starting to listen", disabled: true, live };
  if (pending === "stop") return { label: "Stopping…", aria: "Stopping listening", disabled: true, live };
  if (listening) return { label: "Stop", aria: "Stop listening", disabled: false, live };
  return { label: "Start", aria: "Start listening", disabled: false, live };
}

// Which way a request is going: remembered when the capture goes busy, so a
// state event mid-request doesn't flip "Starting…" to "Stopping…".
export function nextPending(prev, { busy, listening }) {
  if (!busy) return null;
  return prev || (listening ? "stop" : "start");
}
