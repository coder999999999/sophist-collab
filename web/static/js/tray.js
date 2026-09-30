// Pinned tray: the star button in the top bar opens a native <dialog> list.
// Pins persist in localStorage per capture session (see store.js).

import { $, h, icon, fmtClock, isUrl, shortDomain, shortPath } from "./dom.js";
import { KIND_LABEL } from "./plays.js";

export function initTray(ctx) {
  const { store, conv } = ctx;
  const dlg = $("tray");
  const list = $("tray-list");
  const empty = $("tray-empty");

  function render() {
    const items = [...store.pins].reverse();
    empty.hidden = items.length > 0;
    list.replaceChildren(...items.map((p) => {
      const isPlay = p.type === "play";
      const head = h("div", { class: "pin-head" },
        h("span", { class: "play-kind", text: isPlay ? KIND_LABEL[p.kind] || p.kind : "line" }),
        h("span", { class: "pin-title", text: isPlay ? store.resolveText(p.title) : p.speaker || "Line" }),
        h("span", { class: "pin-time", text: fmtClock(p.ts) }));
      const body = isPlay
        ? (p.body ? h("p", { class: "pin-body", text: store.resolveText(p.body) }) : null)
        : h("p", { class: "pin-body" }, h("q", { text: p.text }));
      const show = h("button", { class: "ghost", type: "button" }, "Show in conversation");
      show.addEventListener("click", () => reveal(p));
      const unpin = h("button", { class: "ghost", type: "button" }, "Unpin");
      unpin.addEventListener("click", () => store.unpin(p.id));
      const actions = h("div", { class: "pin-actions" }, show, unpin);
      if (isPlay && p.url) {
        actions.append(isUrl(p.url)
          ? h("a", { class: "ghost", href: p.url, target: "_blank", rel: "noopener noreferrer" }, shortDomain(p.url), icon("external", 12))
          : h("span", { class: "pin-path", title: p.url, text: shortPath(p.url) }));
      }
      return h("li", { class: "pin" }, head, body, actions);
    }));
  }

  function reveal(p) {
    dlg.close();
    if (p.type === "play" && ctx.plays.reveal(p.id)) return;
    const target = p.anchor_utterance_id && document.querySelector(`.utt[data-uid="${CSS.escape(p.anchor_utterance_id)}"]`);
    if (target) requestAnimationFrame(() => conv.flash(target));
  }

  function open() {
    render();
    dlg.showModal();
  }
  $("pinned-btn").addEventListener("click", open);
  $("tray-close").addEventListener("click", () => dlg.close());
  dlg.addEventListener("click", (e) => {
    if (e.target === dlg) dlg.close();
  });

  store.on("pins", () => { if (dlg.open) render(); });
  return { open };
}
