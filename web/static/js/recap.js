// Recap under the top bar: mode in words, minutes in, freshness, the topic,
// up to three gist bullets with real names, and one open question.

import { $, h, storageGet, storageSet, tsMs } from "./dom.js";
import { recapModel, ageWords, minutesWords } from "./logic/recap.js";

const OPEN_KEY = "sophist:recap-open";
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

export function initRecap(ctx) {
  const { store, transport } = ctx;
  const root = $("recap");
  const meta = $("recap-meta");
  const topicEl = $("recap-topic");
  const bullets = $("recap-bullets");
  const openEl = $("recap-open");
  const body = $("recap-body");
  const toggle = $("recap-toggle");
  let shownTopic = null;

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
    const ts = tsMs(store.topic?.ts);
    if (store.topic?.topic && !Number.isNaN(ts)) bits.push(`updated ${ageWords(transport.now() - ts)}`);
    meta.textContent = bits.length ? ` · ${bits.join(" · ")}` : "";
  }

  function render() {
    const m = recapModel(store.topic, (w) => store.resolveSpeaker(w));
    const text = m.topic || placeholder();
    root.classList.toggle("placeholder", !m.topic);
    if (text !== shownTopic) {
      shownTopic = text;
      topicEl.textContent = text;
      if (!reduceMotion.matches) {
        topicEl.classList.remove("fade");
        void topicEl.offsetWidth;
        topicEl.classList.add("fade");
      }
    }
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
