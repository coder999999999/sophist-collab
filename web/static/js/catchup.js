// "Catch me up": the tool bar button opens a small card over the top of the
// view with the latest recap quotes. A separate pill floats at the bottom
// when the transcript is scrolled up and new lines arrived; one tap goes
// back to live. Joining mid-call puts a dot on the Catch me up button.

import { $, h } from "./dom.js";

export function initCatchup(ctx) {
  const { store, conv } = ctx;
  const panel = $("catchup");
  const list = $("catchup-bullets");
  const empty = $("catchup-empty");
  const btn = $("tb-catchup");
  const dot = $("tb-catchup-dot");
  const jump = $("jump-live");
  const jumpText = $("jump-live-text");
  let unseen = 0;
  let open = false;
  let dotTimer = null;

  // ── Recap card ────────────────────────────────────────────────────────────

  function renderPanel() {
    const quotes = store.catchupQuotes();
    list.replaceChildren(...quotes.map(({ who, quote }) => h("li", {},
      who ? h("span", { class: "cu-who", text: who }) : null,
      h("q", { text: quote }))));
    list.hidden = quotes.length === 0;
    empty.hidden = quotes.length > 0;
    $("catchup-full").disabled = store.utterances.length === 0;
  }

  function openPanel() {
    open = true;
    dot.hidden = true;
    renderPanel();
    panel.hidden = false;
    btn.setAttribute("aria-expanded", "true");
    $("catchup-close").focus({ preventScroll: true });
  }

  function close({ restoreFocus = false } = {}) {
    if (!open) return;
    open = false;
    panel.hidden = true;
    btn.setAttribute("aria-expanded", "false");
    if (restoreFocus) btn.focus({ preventScroll: true });
  }

  $("catchup-close").addEventListener("click", () => close({ restoreFocus: true }));

  $("catchup-full").addEventListener("click", () => {
    const latest = store.utterances[store.utterances.length - 1];
    if (!latest) return;
    close();
    if (ctx.isTranscript()) conv.jumpToLive();
    ctx.actions.startAct({ action: "catch_up", anchorId: latest.id });
  });

  // ── Jump to live ──────────────────────────────────────────────────────────

  function renderJump() {
    const show = ctx.isTranscript() && !conv.isAtBottom();
    jump.hidden = !show;
    jumpText.textContent = unseen ? `${unseen} new` : "Live";
    jump.setAttribute("aria-label", unseen ? `${unseen} new lines. Jump to live` : "Jump to live");
  }

  jump.addEventListener("click", () => {
    unseen = 0;
    conv.jumpToLive();
    renderJump();
  });

  conv.onBottomChange((atBottom) => {
    if (atBottom) unseen = 0;
    renderJump();
  });

  store.on("utterance", ({ isNewBeat }) => {
    if (!isNewBeat || conv.shouldStick()) return;
    unseen += 1;
    renderJump();
  });

  store.on("topic", () => {
    if (open) renderPanel();
  });

  store.on("speaker", () => {
    if (open) renderPanel();
  });

  store.on("reset", () => {
    unseen = 0;
    clearTimeout(dotTimer);
    if (store.loadedMidSession) {
      dot.hidden = false;
      dotTimer = setTimeout(() => { dot.hidden = true; }, 3 * 60 * 1000);
    }
    store.loadedMidSession = false;
    if (open) renderPanel();
    renderJump();
  });

  store.on("view", renderJump);

  return { openPanel, close, isOpen: () => open };
}
