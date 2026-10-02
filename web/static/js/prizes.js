// Live prizes: a coloured icon by a person's name when they win something
// (most words so far, best question, icebreaker…). The moment it's won it
// bounces in with confetti and a label pill ("Most words") that stays up
// for a while; hover or focus shows the why. Icons sit on the time row
// under the name, inside the line, so nothing hangs off the column.
// Labels and reasons share one floating bubble pinned to the viewport and
// kept on screen, so the scroller's edge never clips them.
// Badges follow their holder to each new line with their name; a prize
// that changes hands moves to the new holder. All transcript DOM changes
// go through the batcher.

import { $, h, icon, storageGet } from "./dom.js";
import { PRIZE_ICONS, PRIZE_COLORS, PRIZE_LABELS, prizeTip, prizePlan, confettiBits } from "./logic/prizes.js";
import { WRAP_KEY } from "./logic/wrap.js";

const LABEL_MS = 10000; // how long the label stays up after a win
const EDGE = 8; // keep the bubble this far inside the viewport

export function initPrizes(ctx) {
  const { store, conv } = ctx;
  const shown = new Map(); // kind → { key, el }
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)");
  const enabled = () => storageGet(WRAP_KEY, true) !== false;
  const scroller = $("scroller");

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

  // ── The bubble ─────────────────────────────────────────────────────────
  // One at a time: the hovered/focused badge's reason wins over a fresh
  // win's label; when the pointer leaves, the label comes back until its
  // time is up.
  const pop = h("div", { class: "prize-pop", "aria-hidden": "true" });
  document.body.append(pop);
  let hover = null; // badge under the pointer or focus
  let won = null; // { el, until } — badge whose label is up

  function current() {
    if (hover?.isConnected) return { el: hover, tip: true };
    if (won && won.el.isConnected && Date.now() < won.until) return { el: won.el, tip: false };
    return null;
  }

  // New lines push the transcript up without a scroll event, so while the
  // bubble is up it re-pins itself to its badge a few times a second.
  let follower = 0;
  function hide() {
    pop.classList.remove("show");
    clearInterval(follower);
    follower = 0;
  }

  function place() {
    const c = current();
    if (!c) { hide(); return; }
    const r = c.el.getBoundingClientRect();
    const box = scroller?.getBoundingClientRect();
    if (box && (r.bottom < box.top || r.top > box.bottom)) { pop.classList.remove("show"); return; }
    const w = pop.offsetWidth;
    const ht = pop.offsetHeight;
    // Beside the icon (left, so it doesn't cover the name) when it fits;
    // otherwise above it, nudged to stay on screen.
    let left = r.left - w - 8;
    let top = r.top + r.height / 2 - ht / 2;
    if (left < Math.max(box ? box.left : 0, 0) + EDGE) {
      left = Math.min(Math.max(r.left + r.width / 2 - w / 2, EDGE), innerWidth - w - EDGE);
      top = r.top - ht - 8;
      if (top < (box ? box.top : 0) + 4) top = r.bottom + 8;
    }
    pop.style.left = `${Math.round(left)}px`;
    pop.style.top = `${Math.round(top)}px`;
    pop.classList.add("show");
    if (!follower) follower = setInterval(place, 120);
  }

  function render() {
    const c = current();
    if (!c) { hide(); return; }
    pop.classList.toggle("tip", c.tip);
    pop.style.setProperty("--prize", c.el.style.getPropertyValue("--prize"));
    pop.textContent = c.tip ? c.el.dataset.tip : PRIZE_LABELS[c.el.dataset.kind] || "Prize";
    place();
  }

  scroller?.addEventListener("scroll", () => { if (follower) place(); }, { passive: true });
  addEventListener("resize", () => { if (follower) place(); });

  function badge(prize) {
    const tip = prizeTip(prize);
    const el = h("span", {
      class: "prize", tabindex: "0", role: "img", "aria-label": tip,
      style: `--prize:${PRIZE_COLORS[prize.kind] || "var(--spk-5)"}`, dataset: { kind: prize.kind, tip },
    }, icon(PRIZE_ICONS[prize.kind], 15));
    const enter = () => { hover = el; render(); };
    const leave = () => { if (hover === el) { hover = null; render(); } };
    el.addEventListener("mouseenter", enter);
    el.addEventListener("focus", enter);
    el.addEventListener("mouseleave", leave);
    el.addEventListener("blur", leave);
    return el;
  }

  function setTip(el, tip) {
    el.setAttribute("aria-label", tip);
    el.dataset.tip = tip;
    if (hover === el) render();
  }

  // The moment a prize is won: the badge pops in with a ring and a
  // confetti burst; the confetti drifts down for about 2.5 s and the label
  // stays up for LABEL_MS.
  function party(el) {
    won = { el, until: Date.now() + LABEL_MS };
    // After the batcher has put the badge in place, so it can be measured.
    setTimeout(render, 0);
    setTimeout(render, LABEL_MS + 50);
    if (reduce.matches) return;
    el.classList.add("won");
    setTimeout(() => el.classList.remove("won"), 1000);
    for (const b of confettiBits()) {
      const bit = h("span", { class: "prize-bit", style: `--x:${b.x}px;--y:${b.y}px;--r:${b.r}deg;background:${b.color}` });
      el.append(bit);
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
    if (follower) place();
  }

  function clear() {
    for (const { el } of shown.values()) el.remove();
    shown.clear();
    render();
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
      for (const { prize, celebrate: isWin } of plan.place) {
        shown.get(prize.kind)?.el.remove();
        shown.delete(prize.kind);
        const head = headOf(prize.key);
        if (!head) continue;
        const el = badge(prize);
        head.prizes.append(el);
        shown.set(prize.kind, { key: prize.key, el });
        if (celebrate && isWin) party(el);
      }
      render();
    });
  }

  store.on("prizes", (d) => apply(d, { celebrate: true }));
  store.on("utterance", ({ beat, isNewBeat }) => {
    if (isNewBeat && shown.size) conv.schedule(() => follow(beat.speaker));
  });
  store.on("reset", () => { shown.clear(); apply(store.prizes, { celebrate: false }); });

  return { refresh: () => apply(store.prizes, { celebrate: false }) };
}
