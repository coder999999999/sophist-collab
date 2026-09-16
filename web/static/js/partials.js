// Live "still talking" lines from transcript.partial. One faint line per
// stream (loopback / mic / bot) under the conversation; replaced on each
// update, removed on empty text, on the stream's final utterance, or when
// capture stops. Partials are provisional: never selectable, never quoted.

export function initPartials() {
  const spine = document.getElementById("spine");
  const box = document.createElement("div");
  box.className = "live-lines";
  box.setAttribute("aria-hidden", "true");
  spine.after(box);
  const lines = new Map();

  function clear(stream) {
    const el = lines.get(stream);
    if (el) el.remove();
    lines.delete(stream);
  }

  function show(p) {
    const stream = p.stream || "loopback";
    const text = (p.text || "").trim();
    if (!text) return clear(stream);
    let el = lines.get(stream);
    if (!el) {
      el = document.createElement("p");
      el.className = "live-line" + (p.is_user ? " live-user" : "");
      el.append(Object.assign(document.createElement("span"), { className: "live-dot" }));
      el.append(Object.assign(document.createElement("span"), { className: "live-text" }));
      lines.set(stream, el);
      box.append(el);
    }
    el.lastChild.textContent = text;
    const scroller = document.getElementById("scroller");
    if (scroller && scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 120) {
      scroller.scrollTop = scroller.scrollHeight;
    }
  }

  return {
    handle(topic, data) {
      if (topic === "transcript.partial") show(data || {});
      else if (topic === "transcript.utterance") clear((data && data.source) || "loopback");
      else if (topic === "capture.state" && data && data.state !== "listening") {
        for (const s of [...lines.keys()]) clear(s);
      }
    },
  };
}
