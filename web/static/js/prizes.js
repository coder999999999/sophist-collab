// Live prizes: a tiny icon by a person's name when they win something
// (most words so far, best question, icebreaker…) with a sub-second
// confetti pop. Hover shows why. A prize that changes hands moves to the
// new holder's latest name. Icons sit in the name row, positioned so the
// transcript never shifts; all DOM changes go through the batcher.

import { h, icon, storageGet } from "./dom.js";
import { PRIZE_ICONS, prizeTip, prizePlan, confettiBits } from "./logic/prizes.js";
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

  function burst(el) {
    for (const b of confettiBits()) {
      const bit = h("span", { class: "prize-bit", style: `--x:${b.x}px;--y:${b.y}px;--r:${b.r}deg;background:${b.color}` });
      el.append(bit);
      setTimeout(() => bit.remove(), 900);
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
        const el = h("span", { class: "prize", title: prizeTip(prize), dataset: { kind: prize.kind } }, icon(PRIZE_ICONS[prize.kind], 11));
        head.prizes.append(el);
        shown.set(prize.kind, { key: prize.key, el });
        if (celebrate && won && !reduce.matches) burst(el);
      }
    });
  }

  store.on("prizes", (d) => apply(d, { celebrate: true }));
  store.on("reset", () => { shown.clear(); apply(store.prizes, { celebrate: false }); });

  return { refresh: () => apply(store.prizes, { celebrate: false }) };
}
