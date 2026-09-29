// "You were away": the tab was hidden, or you read above the live end, for
// over two minutes while new lines came in. One row at the live end offers
// the catch-up card.

import { h } from "./dom.js";

const AWAY_MS = 2 * 60 * 1000;

export function initAway(ctx) {
  const { store, conv } = ctx;
  let since = null;
  let seenCount = 0;
  let row = null;

  function leave() {
    if (since != null) return;
    since = Date.now();
    seenCount = store.utterances.length;
  }

  function back() {
    if (since == null) return;
    const gone = Date.now() - since;
    const missed = store.utterances.length - seenCount;
    since = null;
    if (gone < AWAY_MS || missed <= 0) return;
    const old = row;
    if (old) conv.mutate(() => old.remove());
    const mins = Math.max(1, Math.round(gone / 60000));
    const btn = h("button", { class: "btn btn-primary callout-focus", type: "button" }, "Catch up");
    btn.addEventListener("click", () => {
      const r = row;
      row = null;
      conv.mutate(() => r?.remove());
      ctx.catchup.openPanel();
    });
    row = h("div", { class: "callout callout-away", dataset: { away: "1" } },
      h("p", { class: "callout-line", text: `You missed ${mins} ${mins === 1 ? "minute" : "minutes"}.` }), btn);
    conv.appendNote(row);
  }

  document.addEventListener("visibilitychange", () => (document.hidden ? leave() : back()));
  conv.onBottomChange((atEnd) => (atEnd ? back() : leave()));
  store.on("reset", () => { row?.remove(); row = null; since = null; });
}
