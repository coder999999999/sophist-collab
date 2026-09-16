// "Catch me up": a pill at the top of the conversation, shown only when the
// user is scrolled up with unseen beats or opened the page mid-session.

import { $, h, fmtAgo, tsMs } from "./dom.js";

export function initCatchup(ctx) {
  const { store, conv, transport } = ctx;
  const wrap = $("catchup");
  const pill = $("catchup-pill");
  const meta = $("catchup-meta");
  const panel = $("catchup-panel");
  const topicEl = $("catchup-topic");
  const list = $("catchup-bullets");
  const empty = $("catchup-empty");
  let unseen = 0;
  let firstUnseenTs = null;
  let joinedLate = false;
  let open = false;
  let joinedTimer = null;

  function sessionStartMs() {
    const s = tsMs(store.capture?.started_at);
    if (!Number.isNaN(s)) return s;
    return tsMs(store.utterances[0]?.timestamp);
  }

  function update() {
    const scrolledUpWithNew = unseen > 0 && !conv.shouldStick();
    wrap.hidden = !(open || scrolledUpWithNew || joinedLate);
    pill.hidden = !(scrolledUpWithNew || joinedLate || open);
    const now = transport.now();
    if (scrolledUpWithNew) {
      const age = firstUnseenTs ? now - firstUnseenTs : 0;
      meta.textContent = age >= 60000 ? `${fmtAgo(age)} unread` : `${unseen} new`;
    } else if (joinedLate) {
      const start = sessionStartMs();
      meta.textContent = Number.isNaN(start) ? "joined mid-call" : `joined ${fmtAgo(now - start)} in`;
    } else {
      meta.textContent = "";
    }
    pill.setAttribute("aria-expanded", String(open));
  }

  function renderPanel() {
    const t = store.topic;
    topicEl.textContent = t?.topic || "";
    topicEl.hidden = !t?.topic;
    const bullets = t?.catchup || [];
    list.replaceChildren(...bullets.map((b) => h("li", { text: b })));
    list.hidden = bullets.length === 0;
    empty.hidden = !!t?.topic;
    $("catchup-full").disabled = store.utterances.length === 0;
  }

  function openPanel() {
    open = true;
    joinedLate = false;
    renderPanel();
    panel.hidden = false;
    update();
    $("catchup-full").focus({ preventScroll: true });
  }

  function close({ restoreFocus = false } = {}) {
    if (!open) return;
    open = false;
    panel.hidden = true;
    update();
    if (restoreFocus && !pill.hidden) pill.focus({ preventScroll: true });
  }

  pill.addEventListener("click", () => (open ? close() : openPanel()));

  $("catchup-live").addEventListener("click", () => {
    close();
    unseen = 0;
    firstUnseenTs = null;
    conv.jumpToLive();
    update();
  });

  $("catchup-full").addEventListener("click", () => {
    const latest = store.utterances[store.utterances.length - 1];
    if (!latest) return;
    close();
    conv.jumpToLive();
    ctx.actions.startAct({ action: "catch_up", anchorId: latest.id });
  });

  conv.onBottomChange((atBottom) => {
    if (atBottom) {
      unseen = 0;
      firstUnseenTs = null;
    }
    update();
  });

  store.on("utterance", ({ utt, isNewBeat }) => {
    if (!isNewBeat || conv.shouldStick()) return;
    unseen += 1;
    if (!firstUnseenTs) firstUnseenTs = tsMs(utt.timestamp) || transport.now();
    update();
  });

  store.on("topic", () => {
    if (open) renderPanel();
  });

  store.on("reset", () => {
    unseen = 0;
    firstUnseenTs = null;
    joinedLate = store.loadedMidSession;
    store.loadedMidSession = false;
    clearTimeout(joinedTimer);
    // The "you joined late" nudge retires on its own after a few minutes.
    if (joinedLate) joinedTimer = setTimeout(() => { joinedLate = false; update(); }, 3 * 60 * 1000);
    if (open) renderPanel();
    update();
  });

  store.on("capture", update);
  store.on("selection", update);
  setInterval(update, 15000);

  return { openPanel, close, isOpen: () => open };
}
