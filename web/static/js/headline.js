// Headline strip under the topbar: mode emoji tile, the live topic, and a
// ticker of the latest catch-up quotes. Mode sets the accent for the whole
// page via body[data-mode].

import { $, h } from "./dom.js";
import { MODE_EMOJI, effectiveMode } from "./modes.js";

const TICKER_PX_PER_S = 36;
const TICKER_MIN_S = 14;
const TICKER_GAP_PX = 40;
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

export function initHeadline(ctx) {
  const { store } = ctx;
  const root = $("headline");
  const emoji = $("hl-emoji");
  const topicEl = $("hl-topic");
  const ticker = $("ticker");
  const track = $("ticker-track");
  let shownTopic = null;
  let shownQuotes = "";
  let shownMode = null;
  let swapTimer = null;
  let fadeTimer = null;
  let layoutQueued = false;

  // ── Mode ──────────────────────────────────────────────────────────────────

  function renderMode() {
    const m = effectiveMode(store);
    if (m.mode === shownMode) return;
    shownMode = m.mode;
    root.dataset.mode = m.mode;
    document.body.dataset.mode = m.mode;
    emoji.textContent = MODE_EMOJI[m.mode] || MODE_EMOJI.unknown;
    if (!reduceMotion.matches) {
      emoji.classList.remove("bump");
      void emoji.offsetWidth;
      emoji.classList.add("bump");
    }
  }

  // ── Topic ─────────────────────────────────────────────────────────────────

  function placeholder() {
    if (!store.isListening) return store.utterances.length ? "Not listening" : "Press Start to listen in";
    return "Listening… topic in about 15 s";
  }

  function renderTopic({ pulse = false } = {}) {
    const t = store.topic?.topic || "";
    const text = t || placeholder();
    root.classList.toggle("placeholder", !t);
    if (pulse && !reduceMotion.matches) {
      root.classList.remove("pulse");
      void root.offsetWidth;
      root.classList.add("pulse");
    }
    if (text === shownTopic) return;
    const first = shownTopic === null;
    shownTopic = text;
    clearTimeout(swapTimer);
    const apply = () => {
      topicEl.textContent = text;
      topicEl.title = t;
      topicEl.classList.remove("leaving", "entering");
      if (!first && !reduceMotion.matches) {
        void topicEl.offsetWidth;
        topicEl.classList.add("entering");
      }
    };
    if (first || reduceMotion.matches) apply();
    else {
      topicEl.classList.add("leaving");
      swapTimer = setTimeout(apply, 180);
    }
  }

  // ── Ticker ────────────────────────────────────────────────────────────────

  function parseQuote(s) {
    const m = /^(.*?):\s*["“](.*)["”]\s*$/.exec(s);
    if (m) return { who: m[1], quote: m[2] };
    return { who: "", quote: String(s).replace(/^["“]|["”]$/g, "") };
  }

  function buildSet(quotes) {
    const set = h("span", { class: "tk-set" });
    quotes.forEach((q, i) => {
      const { who, quote } = parseQuote(q);
      if (i) set.append(h("span", { class: "tk-sep", "aria-hidden": "true", text: "◆" }));
      set.append(h("span", { class: "tk-item" },
        who ? h("span", { class: "tk-who", text: who }) : null,
        h("q", { class: "tk-quote", text: quote })));
    });
    return set;
  }

  function layoutTicker() {
    const set = track.querySelector(".tk-set:not(.dup)");
    if (!set) return;
    const w = set.scrollWidth;
    const scroll = !reduceMotion.matches && w > ticker.clientWidth;
    track.classList.toggle("scrolling", scroll);
    ticker.classList.toggle("scrolling", scroll);
    let dup = track.querySelector(".tk-set.dup");
    if (scroll) {
      if (!dup) {
        dup = set.cloneNode(true);
        dup.classList.add("dup");
        dup.setAttribute("aria-hidden", "true");
        track.append(dup);
      }
      track.style.setProperty("--tk-w", `${w + TICKER_GAP_PX}px`);
      track.style.setProperty("--tk-dur", `${Math.max(TICKER_MIN_S, (w + TICKER_GAP_PX) / TICKER_PX_PER_S).toFixed(1)}s`);
    } else if (dup) {
      dup.remove();
    }
  }

  function queueLayout() {
    if (layoutQueued) return;
    layoutQueued = true;
    requestAnimationFrame(() => {
      layoutQueued = false;
      layoutTicker();
    });
  }

  function renderTicker() {
    const quotes = Array.isArray(store.topic?.catchup) ? store.topic.catchup.filter(Boolean) : [];
    const key = quotes.join("");
    ticker.hidden = quotes.length === 0;
    if (key === shownQuotes) return;
    shownQuotes = key;
    clearTimeout(fadeTimer);
    const swap = () => {
      track.replaceChildren(buildSet(quotes));
      track.style.removeProperty("--tk-w");
      layoutTicker();
      ticker.classList.remove("fading");
    };
    if (!track.childNodes.length || reduceMotion.matches) swap();
    else {
      ticker.classList.add("fading");
      fadeTimer = setTimeout(swap, 200);
    }
  }

  // ── Wiring ────────────────────────────────────────────────────────────────

  function renderAll() {
    renderMode();
    renderTopic();
    renderTicker();
  }

  store.on("reset", renderAll);
  store.on("topic", (d) => {
    renderMode();
    renderTopic({ pulse: !!d?.beat_break });
    renderTicker();
  });
  store.on("goal", renderMode);
  store.on("capture", () => renderTopic());
  store.on("utterance", () => renderTopic());
  window.addEventListener("resize", queueLayout);
  reduceMotion.addEventListener?.("change", () => {
    shownQuotes = "";
    renderTicker();
  });

  renderAll();
  return { layout: queueLayout };
}
