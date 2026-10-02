// Recap under the top bar: mode in words, minutes in, freshness, the topic,
// the subject before it, up to three gist bullets with real names, and one
// open question.

import { $, h, fmtClock, openPopover, closePopover, togglePopover, storageGet, storageSet, tsMs } from "./dom.js";
import { recapModel, ageWords, minutesWords, resolvePseudonyms } from "./logic/recap.js";
import { previousTopic } from "./logic/topics.js";

const OPEN_KEY = "sophist:recap-open";
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
// How long a new subject keeps its accent ("new topic" in the meta line).
const NEW_FOR_MS = 8000;
// Old topic fades up and out, then the new one fades in (main.css).
const LEAVE_MS = 220;

export function initRecap(ctx) {
  const { store, transport } = ctx;
  const root = $("recap");
  const meta = $("recap-meta");
  const topicEl = $("recap-topic");
  const beforeEl = $("recap-before");
  const beforeBtn = $("recap-before-btn");
  const topicsPop = $("topics-pop");
  const bullets = $("recap-bullets");
  const openEl = $("recap-open");
  const body = $("recap-body");
  const toggle = $("recap-toggle");
  let shownTopic = null;
  let shownKey = null;
  let newUntil = 0;
  let newTimer = 0;
  let leaveTimer = 0;

  const short = () => window.innerHeight < 700;
  let open = storageGet(OPEN_KEY, null);

  function isOpen() {
    return open === null ? !short() : open === true;
  }

  function renderOpen() {
    const o = isOpen();
    body.hidden = !o;
    toggle.textContent = o ? "Hide recap" : "Show recap";
    toggle.setAttribute("aria-expanded", String(o));
  }

  toggle.addEventListener("click", () => {
    open = !isOpen();
    storageSet(OPEN_KEY, open);
    renderOpen();
  });

  function placeholder() {
    if (!store.isListening) return store.utterances.length ? "Not listening" : "Press Start to listen in";
    return "Listening. The topic shows up after a few lines.";
  }

  function renderMeta() {
    const bits = [];
    const start = tsMs(store.capture?.started_at);
    if (store.isListening && !Number.isNaN(start)) bits.push(minutesWords(transport.now() - start));
    const fresh = performance.now() < newUntil;
    const ts = tsMs(store.topic?.ts);
    if (fresh) bits.push("new topic");
    else if (store.topic?.topic && !Number.isNaN(ts)) bits.push(`updated ${ageWords(transport.now() - ts)}`);
    meta.textContent = bits.length ? ` · ${bits.join(" · ")}` : "";
    meta.classList.toggle("is-new", fresh);
  }

  function restart(cls) {
    topicEl.classList.remove("fade", "entering", "leaving");
    void topicEl.offsetWidth;
    if (cls) topicEl.classList.add(cls);
  }

  // A new subject: the old line fades up and out, the new one rises in,
  // and the meta line says "new topic" in the accent for a few seconds.
  // A reworded draft (or the first topic) gets the plain quick fade.
  function showTopic(text, isNew) {
    if (isNew) {
      newUntil = performance.now() + NEW_FOR_MS;
      clearTimeout(newTimer);
      newTimer = setTimeout(renderMeta, NEW_FOR_MS + 50);
    }
    if (reduceMotion.matches) {
      clearTimeout(leaveTimer);
      leaveTimer = 0;
      topicEl.textContent = text;
      return;
    }
    if (!isNew) {
      if (leaveTimer) return; // the pending swap picks up shownTopic
      topicEl.textContent = text;
      restart("fade");
      return;
    }
    if (leaveTimer) return;
    restart("leaving");
    leaveTimer = setTimeout(() => {
      leaveTimer = 0;
      topicEl.textContent = shownTopic;
      restart("entering");
    }, LEAVE_MS);
  }

  function renderBefore() {
    const prev = previousTopic(store.topicHistory);
    beforeEl.hidden = !prev;
    if (!prev) {
      if (!topicsPop.hidden) closePopover({ returnFocus: false });
      return;
    }
    const when = fmtClock(prev.ts);
    const count = store.topicHistory.length;
    beforeBtn.replaceChildren(
      h("span", { class: "recap-before-label", text: "Before" }),
      ` · ${store.resolveText(prev.topic)}`,
      when ? h("span", { class: "recap-before-time", text: ` · ${when}` }) : null,
    );
    beforeBtn.setAttribute("aria-label", `Before: ${store.resolveText(prev.topic)}. Show all ${count} topics this session`);
    if (!topicsPop.hidden) buildTopicsPop();
  }

  // Where a subject started: its divider in the transcript, else the line
  // it was anchored to. Null once that line has left the ring.
  function anchorEl(entry) {
    const id = entry.anchor_utterance_id;
    if (!id) return null;
    const esc = CSS.escape(id);
    return document.querySelector(`.sep[data-anchor="${esc}"]`) || document.querySelector(`.utt[data-uid="${esc}"]`);
  }

  function buildTopicsPop() {
    const list = [...store.topicHistory].reverse();
    topicsPop.replaceChildren(
      h("div", { class: "pop-head" }, h("h2", { class: "pop-title", text: "Topics so far" })),
      h("ol", { class: "topic-list" }, list.map((entry, i) => {
        const el = anchorEl(entry);
        const when = fmtClock(entry.ts);
        return h("li", {},
          h("button", {
            class: `topic-row${i === 0 ? " current" : ""}`,
            type: "button",
            disabled: !el,
            title: el ? "Jump to where this started" : "No longer in the transcript",
            onclick: () => {
              closePopover({ returnFocus: false });
              const target = anchorEl(entry);
              if (target) ctx.conv?.flash(target);
            },
          },
          h("span", { class: "topic-row-text", text: store.resolveText(entry.topic) }),
          h("span", { class: "topic-row-time", text: i === 0 ? (when ? `now · since ${when}` : "now") : when })));
      })),
      h("p", { class: "pop-foot", text: "Kept for this session only." }),
    );
  }

  beforeBtn.addEventListener("click", () => {
    if (topicsPop.hidden) {
      buildTopicsPop();
      openPopover(topicsPop, beforeBtn);
    } else {
      togglePopover(topicsPop, beforeBtn);
    }
  });

  function render() {
    const m = recapModel(store.topic, (w) => store.resolveSpeaker(w));
    const text = m.topic || placeholder();
    root.classList.toggle("placeholder", !m.topic);
    // A new subject is a new last entry; a reword keeps its ts and anchor,
    // and a late speaker name only changes the resolved text.
    const last = store.topicHistory[store.topicHistory.length - 1];
    const key = last ? `${last.ts}|${last.anchor_utterance_id}` : null;
    const isNew = key !== shownKey && shownKey !== null && store.topicHistory.length > 1;
    shownKey = key;
    if (text !== shownTopic) {
      shownTopic = text;
      showTopic(text, isNew);
    }
    renderBefore();
    bullets.replaceChildren(...m.bullets.map((b) => h("li", {},
      b.who ? h("b", { class: "recap-who", text: b.who }) : null,
      b.who ? " " : null,
      b.text)));
    bullets.hidden = m.bullets.length === 0;
    openEl.hidden = !m.openQuestion;
    openEl.replaceChildren(...(m.openQuestion ? [h("span", { class: "recap-open-label", text: "Still open" }), ` · ${m.openQuestion}`] : []));
    renderMeta();
  }

  store.on("reset", render);
  store.on("topic", render);
  store.on("speaker", render);
  store.on("capture", render);
  store.on("utterance", () => { if (!store.topic?.topic) render(); });
  setInterval(renderMeta, 5000);
  window.addEventListener("resize", () => { if (open === null) renderOpen(); });

  renderOpen();
  render();
  return { render };
}
