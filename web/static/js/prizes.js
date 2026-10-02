// Live prizes: a coloured chip by a person's name when they win something
// (most words so far, best question, icebreaker…). The moment it's won it
// bounces in with confetti and its label showing, then folds down to just
// the icon after a while; hover or focus opens it again with the why.
// Badges follow their holder to each new line with their name; a prize
// that changes hands moves to the new holder. Badges sit in the name row,
// positioned so the transcript never shifts; all DOM changes go through
// the batcher.

import { h, icon, storageGet } from "./dom.js";
import { PRIZE_ICONS, PRIZE_COLORS, PRIZE_LABELS, prizeTip, prizePlan, confettiBits } from "./logic/prizes.js";
import { WRAP_KEY } from "./logic/wrap.js";

export function initPrizes(ctx) {
  const { store, conv } = ctx;
  const shown = new Map(); // kind → { key, el }
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)");
  const enabled = () => storageGet(WRAP_KEY, true) !== false;

  // The holder's most recent beat that shows their name.
  function headOf(key) {
    for (let i = store.beats.length - 1; i >= 0; i--) {
      const beat = store.beats[i];
      if (beat.speaker !== key) continue;
      const p = conv.getParts(beat.id);
      if (p?.prizes && p.el.isConnected && !p.el.classList.contains("cont")) return p;
    }
    return null;
  }

  const OPEN_MS = 10000; // how long the label stays out after a win

  function badge(prize) {
    const tip = prizeTip(prize);
    const el = h("span", {
      class: "prize", tabindex: "0", role: "img", "aria-label": tip,
      style: `--prize:${PRIZE_COLORS[prize.kind] || "var(--spk-5)"}`, dataset: { kind: prize.kind },
    },
      h("span", { class: "prize-icon" }, icon(PRIZE_ICONS[prize.kind], 16)),
      h("span", { class: "prize-label", text: PRIZE_LABELS[prize.kind] || "Prize" }),
      h("span", { class: "prize-tip", text: tip }));
    el.addEventListener("mouseenter", () => placeLabel(el));
    el.addEventListener("focus", () => placeLabel(el));
    return el;
  }

  // The label grows leftward from the icon; when the name column leaves
  // no room for it (long name, narrow window) it pops up above instead.
  const narrow = window.matchMedia("(max-width: 600px)");
  function clipLeft(el) {
    for (let p = el.parentElement; p; p = p.parentElement) {
      if (getComputedStyle(p).overflowX !== "visible") return p.getBoundingClientRect().left;
    }
    return 0;
  }
  function placeLabel(el) {
    if (narrow.matches) { el.classList.remove("up"); return; }
    const need = el.querySelector(".prize-label").scrollWidth + 10;
    el.classList.toggle("up", el.getBoundingClientRect().left - need < clipLeft(el) + 4);
  }

  function setTip(el, tip) {
    el.setAttribute("aria-label", tip);
    el.querySelector(".prize-tip").textContent = tip;
  }

  // The moment a prize is won: the chip pops in with its label out, a
  // ring and a confetti burst from the icon; the confetti drifts down for
  // about 2.5 s and the label folds away after OPEN_MS.
  function party(el) {
    placeLabel(el);
    el.classList.add("open");
    setTimeout(() => conv.schedule(() => el.classList.remove("open")), OPEN_MS);
    if (reduce.matches) return;
    el.classList.add("won");
    setTimeout(() => el.classList.remove("won"), 1000);
    const at = el.querySelector(".prize-icon");
    for (const b of confettiBits()) {
      const bit = h("span", { class: "prize-bit", style: `--x:${b.x}px;--y:${b.y}px;--r:${b.r}deg;background:${b.color}` });
      at.append(bit);
      setTimeout(() => bit.remove(), 2500);
    }
  }

  // Badges travel with their holder: when that person's name shows up on
  // a new line, their prizes move there (no replayed animation).
  function follow(key) {
    const head = headOf(key);
    if (!head) return;
    for (const s of shown.values()) {
      if (s.key !== key || s.el.parentNode === head.prizes) continue;
      s.el.classList.add("carried");
      head.prizes.append(s.el);
    }
  }

  function clear() {
    for (const { el } of shown.values()) el.remove();
    shown.clear();
  }

  function apply(payload, { celebrate }) {
    conv.schedule(() => {
      if (!enabled()) { clear(); return; }
      for (const [kind, s] of shown) if (!s.el.isConnected) shown.delete(kind);
      const current = new Map([...shown].map(([kind, s]) => [kind, s.key]));
      const plan = prizePlan(current, payload);
      for (const kind of plan.drop) {
        shown.get(kind)?.el.remove();
        shown.delete(kind);
      }
      for (const p of plan.update) setTip(shown.get(p.kind).el, prizeTip(p));
      for (const { prize, celebrate: won } of plan.place) {
        shown.get(prize.kind)?.el.remove();
        shown.delete(prize.kind);
        const head = headOf(prize.key);
        if (!head) continue;
        const el = badge(prize);
        head.prizes.append(el);
        shown.set(prize.kind, { key: prize.key, el });
        if (celebrate && won) party(el);
      }
    });
  }

  store.on("prizes", (d) => apply(d, { celebrate: true }));
  store.on("utterance", ({ beat, isNewBeat }) => {
    if (isNewBeat && shown.size) conv.schedule(() => follow(beat.speaker));
  });
  store.on("reset", () => { shown.clear(); apply(store.prizes, { celebrate: false }); });

  return { refresh: () => apply(store.prizes, { celebrate: false }) };
}
