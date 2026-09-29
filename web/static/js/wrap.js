// "That's a wrap": the end-of-session highlights card
// (docs/superpowers/specs/2026-09-29-session-wrap-highlights-design.md).
// One card at the end of the transcript after Stop; nothing during the call.
// All DOM changes go through the conversation batcher (conv.appendNote /
// conv.mutate) so the reader's line never drifts.

import { h, icon, fmtClock, copyText, toast, storageGet } from "./dom.js";
import { wrapModel, wrapText, WRAP_KEY } from "./logic/wrap.js";

export function initWrap(ctx) {
  const { store, conv } = ctx;
  let card = null;
  let dismissedKey = null;

  const enabled = () => storageGet(WRAP_KEY, true) !== false;
  const keyOf = (w) => (w ? `${w.session_started}|${w.session_ended}` : null);

  function nameOf(who) {
    if (!who) return "";
    if (who.is_user) return "You";
    // Prefer the latest name the transcript knows (renames after Stop).
    for (let i = store.utterances.length - 1; i >= 0; i--) {
      const u = store.utterances[i];
      if (u.speaker_label === who.speaker_label && !u.is_user) return store.speakerName(u);
    }
    return who.display_name || String(who.speaker_label || "").replace(/^Speaker_/, "Speaker ");
  }

  function colorOf(who) {
    const color = store.speakerColor(who.speaker_label, who.is_user);
    return { color, tint: color.replace(/\)$/, "-tint)") };
  }

  function build(model) {
    const rows = model.rows.map((r) => h("li", { class: "wrap-row" },
      h("span", { class: "wrap-dot", style: `color:${r.color};background:${r.tint}`, "aria-hidden": "true", text: r.initial }),
      h("div", { class: "wrap-body" },
        h("p", { class: "wrap-what" },
          h("span", { class: "wrap-name", style: `color:${r.color}`, text: r.name }),
          h("span", { class: "wrap-sep", "aria-hidden": "true", text: " · " }),
          h("span", { class: "wrap-title", text: r.title })),
        r.quote || r.receipt ? h("p", { class: "wrap-receipt" },
          r.quote ? h("q", { class: "wrap-quote", text: r.quote }) : null,
          r.quote && r.receipt ? " · " : null,
          r.receipt || null) : null)));

    const fight = model.disagreement ? h("div", { class: "wrap-fight" },
      h("p", { class: "wrap-fight-label" }, "Friendly disagreement"),
      h("p", { class: "wrap-fight-title", text: model.disagreement.title }),
      h("p", { class: "wrap-receipt", text: model.disagreement.detail })) : null;

    const copy = h("button", { class: "btn btn-quiet", type: "button" }, icon("copy", 14), "Copy as text");
    copy.addEventListener("click", async () => {
      const ok = await copyText(wrapText(model));
      toast(ok ? "Copied" : "Couldn't copy. Select the card text instead.", { kind: ok ? "info" : "error" });
    });
    const dismiss = h("button", { class: "btn btn-quiet", type: "button" }, "Dismiss");
    dismiss.addEventListener("click", () => {
      dismissedKey = keyOf(store.wrap);
      remove();
    });

    return h("section", { class: "wrap-card", "aria-label": "Session highlights", dataset: { wrap: "1" } },
      h("p", { class: "wrap-meta", text: model.meta }),
      h("div", { class: "wrap-head" },
        h("h2", { class: "wrap-heading", text: "That's a wrap" }),
        h("span", { class: "wrap-label" }, icon("star", 12), "Highlights")),
      h("ul", { class: "wrap-rows" }, rows),
      fight,
      h("div", { class: "wrap-actions" }, copy, dismiss));
  }

  function remove() {
    const old = card;
    card = null;
    if (old) conv.mutate(() => old.remove());
  }

  function render() {
    const wrap = store.wrap;
    const model = enabled() && wrap && keyOf(wrap) !== dismissedKey
      ? wrapModel(wrap, { nameOf, colorOf, clock: (iso) => fmtClock(iso) })
      : null;
    if (!model) {
      remove();
      return;
    }
    const next = build(model);
    const old = card;
    card = next;
    if (old && old.isConnected) conv.mutate(() => old.replaceWith(next));
    else conv.appendNote(next);
  }

  store.on("wrap", render);
  store.on("reset", () => { card = null; render(); });

  return { refresh: render };
}
