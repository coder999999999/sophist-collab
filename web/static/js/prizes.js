// Live prizes: a badge by a person's name when they win something (most
// words so far, best question, icebreaker…), celebrated with a bounce,
// confetti and a floating label for about two seconds. Hover shows why.
// Badges follow their holder to each new line with their name; a prize
// that changes hands moves to the new holder. Badges sit in the name row,
// positioned so the transcript never shifts; all DOM changes go through
// the batcher.

import { h, icon, storageGet } from "./dom.js";
import { PRIZE_ICONS, PRIZE_SHOUTS, prizeTip, prizePlan, confettiBits } from "./logic/prizes.js";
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

  // The moment a prize is won: bounce + ring, a confetti burst, and a
  // label floating up; the confetti drifts down for about 2.5 s, then
  // just the quiet badge remains.
  function party(el, kind) {
    el.classList.add("won");
    setTimeout(() => el.classList.remove("won"), 1000);
    for (const b of confettiBits()) {
      const bit = h("span", { class: "prize-bit", style: `--x:${b.x}px;--y:${b.y}px;--r:${b.r}deg;background:${b.color}` });
      el.append(bit);
      setTimeout(() => bit.remove(), 2500);
    }
    const shout = h("span", { class: "prize-shout", text: PRIZE_SHOUTS[kind] || "Prize!" });
    el.append(shout);
    setTimeout(() => shout.remove(), 2000);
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
      for (const p of plan.update) shown.get(p.kind).el.title = prizeTip(p);
      for (const { prize, celebrate: won } of plan.place) {
        shown.get(prize.kind)?.el.remove();
        shown.delete(prize.kind);
        const head = headOf(prize.key);
        if (!head) continue;
        const el = h("span", { class: "prize", title: prizeTip(prize), dataset: { kind: prize.kind } }, icon(PRIZE_ICONS[prize.kind], 12));
        head.prizes.append(el);
        shown.set(prize.kind, { key: prize.key, el });
        if (celebrate && won && !reduce.matches) party(el, prize.kind);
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
