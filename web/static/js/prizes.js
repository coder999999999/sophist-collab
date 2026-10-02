// Live prizes: each person who holds a prize gets one small word tag under
// their name ("Most words", or "3 prizes" when they hold several), and
// whoever leads with two or more wears a gold crown on their avatar. A
// fresh win pops the tag with confetti and shows that prize's name for a
// while; a new leader gets the crown with its own burst. Hover or focus
// shows the why in one floating bubble kept on screen.
// Tags and the crown follow their holder to each new line with their name.
// All transcript DOM changes go through the batcher.

import { $, h, icon, storageGet } from "./dom.js";
import { PRIZE_LABELS, prizeTip, prizesByHolder, tagFor, crownHolder, confettiBits } from "./logic/prizes.js";
import { WRAP_KEY } from "./logic/wrap.js";

const FLASH_MS = 10000; // a fresh win's name stays on the tag this long
const EDGE = 8; // keep the bubble this far inside the viewport

export function initPrizes(ctx) {
  const { store, conv } = ctx;
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)");
  const enabled = () => storageGet(WRAP_KEY, true) !== false;
  const scroller = $("scroller");

  const tags = new Map(); // holder key → tag element
  const flash = new Map(); // holder key → { kind, until }
  let crown = null; // the crown element, once made
  let crownKey = null;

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

  // ── The bubble (hover / focus) ─────────────────────────────────────────
  const pop = h("div", { class: "prize-pop", "aria-hidden": "true" });
  document.body.append(pop);
  let hover = null;
  let follower = 0; // re-pins the bubble while lines arrive (no scroll event)

  function hide() {
    pop.classList.remove("show");
    clearInterval(follower);
    follower = 0;
  }

  function place() {
    if (!hover?.isConnected) { hide(); return; }
    const r = hover.getBoundingClientRect();
    const box = scroller?.getBoundingClientRect();
    if (box && (r.bottom < box.top || r.top > box.bottom)) { pop.classList.remove("show"); return; }
    const w = pop.offsetWidth;
    const ht = pop.offsetHeight;
    // Beside the tag (left, clear of the name) when it fits; else above.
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

  function showTip() {
    if (!hover?.isConnected) { hide(); return; }
    pop.style.setProperty("--prize", hover.style.getPropertyValue("--prize"));
    pop.textContent = hover.dataset.tip || "";
    place();
  }

  scroller?.addEventListener("scroll", () => { if (follower) place(); }, { passive: true });
  addEventListener("resize", () => { if (follower) place(); });

  function hoverable(el) {
    const enter = () => { hover = el; showTip(); };
    const leave = () => { if (hover === el) { hover = null; hide(); } };
    el.addEventListener("mouseenter", enter);
    el.addEventListener("focus", enter);
    el.addEventListener("mouseleave", leave);
    el.addEventListener("blur", leave);
    return el;
  }

  function setTip(el, tip) {
    if (el.dataset.tip === tip) return;
    el.dataset.tip = tip;
    el.setAttribute("aria-label", tip.replace(/\n/g, ". "));
    if (hover === el) showTip();
  }

  // A win: a bounce and a confetti burst that drifts down for about 2.5 s.
  function party(el) {
    if (reduce.matches) return;
    el.classList.remove("won");
    void el.offsetWidth;
    el.classList.add("won");
    setTimeout(() => el.classList.remove("won"), 1000);
    for (const b of confettiBits()) {
      const bit = h("span", { class: "prize-bit", style: `--x:${b.x}px;--y:${b.y}px;--r:${b.r}deg;background:${b.color}` });
      el.append(bit);
      setTimeout(() => bit.remove(), 2500);
    }
  }

  function makeTag() {
    return hoverable(h("span", { class: "prize", tabindex: "0", role: "img" }, h("span", { class: "prize-text" })));
  }

  function makeCrown() {
    return hoverable(h("span", { class: "prize-crown", tabindex: "0", role: "img" }, icon("crown", 18)));
  }

  // Bring tags and the crown in line with the latest prizes. `won` lists
  // holders whose tag should celebrate; `celebrate` allows a crown burst.
  function render({ won = [], celebrate = false } = {}) {
    const groups = enabled() ? prizesByHolder(store.prizes) : new Map();
    const now = Date.now();

    for (const [key, el] of tags) {
      if (groups.has(key)) continue;
      el.remove();
      tags.delete(key);
      flash.delete(key);
    }
    for (const [key, group] of groups) {
      const head = headOf(key);
      let el = tags.get(key);
      if (!head) { el?.remove(); tags.delete(key); continue; }
      if (!el) { el = makeTag(); tags.set(key, el); }
      else if (el.parentNode !== head.prizes) el.classList.add("carried");
      if (el.parentNode !== head.prizes) head.prizes.append(el);
      const f = flash.get(key);
      const t = tagFor(group, f && f.until > now ? f.kind : null);
      el.firstChild.textContent = t.text;
      el.style.setProperty("--prize", t.color);
      setTip(el, group.map((p) => prizeTip(p)).join("\n"));
    }
    for (const key of won) if (tags.get(key)?.isConnected) party(tags.get(key));

    const next = crownHolder(groups, crownKey);
    const moved = next !== crownKey;
    crownKey = next;
    const head = next ? headOf(next) : null;
    if (!head) {
      crown?.remove();
    } else {
      if (!crown) crown = makeCrown();
      else if (!moved && crown.parentNode && crown.previousSibling !== head.av) crown.classList.add("carried");
      if (crown.previousSibling !== head.av) head.av.after(crown);
      const names = groups.get(next).map((p) => PRIZE_LABELS[p.kind]).join(", ");
      setTip(crown, `Most prizes · ${names}`);
      if (moved) {
        crown.classList.remove("carried");
        if (celebrate) party(crown);
      }
    }
    if (hover && !hover.isConnected) { hover = null; hide(); }
  }

  store.on("prizes", (d) => {
    const now = Date.now();
    const won = [];
    for (const p of d?.prizes || []) {
      if (!(d.changed || []).includes(p.kind) || !p.key || !PRIZE_LABELS[p.kind]) continue;
      flash.set(p.key, { kind: p.kind, until: now + FLASH_MS });
      won.push(p.key);
    }
    conv.schedule(() => render({ won, celebrate: true }));
    if (won.length) setTimeout(() => conv.schedule(() => render()), FLASH_MS + 50);
  });
  store.on("utterance", ({ isNewBeat }) => {
    if (isNewBeat && (tags.size || crown?.isConnected)) conv.schedule(() => render());
  });
  store.on("reset", () => { flash.clear(); crownKey = null; conv.schedule(() => render()); });

  return { refresh: () => conv.schedule(() => render()) };
}
