// DOM for one callout. Looks come from logic/callouts.js; plays.js decides
// placement and which card is open.

import { h, copyText, toast, fmtClock, snippet } from "./dom.js";
import { stripYouCould, suggestLabel } from "./logic/callouts.js";

// Local copy: importing plays.js here would make a cycle (plays imports us).
const SOURCE_LABEL = { notes: "notes", web: "web", wikipedia: "Wikipedia" };

function sourceText(play) {
  return play.source && play.source !== "model" ? SOURCE_LABEL[play.source] || play.source : "";
}

export function buildCallout(play, look, ctx, { expanded = false, onToggle, onAnother } = {}) {
  const { store } = ctx;
  const anchor = store.uttById.get(play.anchor_utterance_id);
  const anchorName = anchor ? store.speakerName(anchor) : "";
  const title = store.resolveText(play.title);
  const root = h("div", { class: `callout callout-${look}`, dataset: { callout: look, playId: play.id } });
  const view = { root, look, setExpanded() {} };

  if (look === "term") {
    const src = sourceText(play);
    root.append(
      h("p", { class: "callout-gloss" }, h("b", { text: play.quote }), `: ${title}`),
      src ? h("span", { class: "callout-src", text: src }) : null,
      h("button", { class: "btn btn-quiet callout-focus callout-more", type: "button", onClick: () => ctx.drawer.open(play.id) }, "More"));
    return view;
  }

  if (look === "earlier") {
    const q = (play.quote || "").toLowerCase();
    const hit = q ? store.utterances.find((u) => u.text.toLowerCase().includes(q)) : null;
    const line = h("p", { class: "callout-line" }, title);
    if (hit && hit.id !== play.anchor_utterance_id) {
      const at = h("button", { class: "callout-link callout-focus", type: "button" }, `at ${fmtClock(hit.timestamp)}`);
      at.addEventListener("click", () => ctx.conv.flash(document.querySelector(`.utt[data-uid="${CSS.escape(hit.id)}"]`)));
      line.append(" ", at);
    }
    root.append(line);
    return view;
  }

  if (look === "away") {
    const open = h("button", { class: "btn btn-primary callout-focus", type: "button", onClick: () => ctx.drawer.open(play.id) }, "Read");
    root.append(h("p", { class: "callout-line", text: title }), open);
    return view;
  }

  if (look === "quiet") {
    const row = h("button", { class: "callout-row callout-focus", type: "button", "aria-haspopup": "dialog" },
      h("span", { class: "callout-row-text", text: title }),
      sourceText(play) ? h("span", { class: "callout-src", text: sourceText(play) }) : null);
    row.addEventListener("click", () => ctx.drawer.open(play.id, { from: row }));
    root.append(row);
    return view;
  }

  // suggest / angle: a card with a one-line folded state
  const label = suggestLabel(play, anchorName);
  const text = look === "suggest" ? stripYouCould(title) : title;
  const why = play.quote ? `on “${snippet(play.quote, 40)}”` : anchorName ? `on ${anchorName}'s point at ${fmtClock(anchor?.timestamp)}` : "";
  const head = h("button", { class: "callout-head callout-focus", type: "button", "aria-expanded": String(expanded) },
    h("span", { class: "callout-label", text: label }),
    why ? h("span", { class: "callout-why", text: ` · ${why}` }) : null);
  head.addEventListener("click", () => onToggle?.(play.id));
  const body = h("p", { class: "callout-text", text });
  const copy = h("button", { class: "btn btn-quiet", type: "button" }, "Copy");
  copy.addEventListener("click", async () => toast((await copyText(text)) ? "Copied" : "Couldn't copy", { timeout: 2000 }));
  const dig = h("button", { class: "btn btn-quiet", type: "button" }, "Dig in");
  dig.addEventListener("click", () => ctx.drawer.open(play.id, { from: dig }));
  const another = h("button", { class: "btn btn-quiet", type: "button", onClick: () => onAnother?.(play.id) }, "Another");
  const dismiss = h("button", { class: "btn btn-quiet callout-dismiss", type: "button", onClick: () => ctx.plays.dismiss(play.id) }, "Dismiss");
  root.append(head, body, h("div", { class: "callout-actions" }, copy, dig, another, dismiss));
  view.setExpanded = (on) => {
    root.classList.toggle("folded", !on);
    head.setAttribute("aria-expanded", String(on));
  };
  view.setExpanded(expanded);
  return view;
}
