// Drawer: a slide-over for one play — full body, quote, source, feedback,
// and a "dig deeper" thread of follow-up answers (plays of kind "answer"
// whose parent_id is this card). Non-modal: the stream stays usable and
// tapping another card just swaps the contents.

import { $, h, icon, fmtMs, fmtUsdPrecise, shortModel, isUrl, shortDomain, shortPath, copyText, toast } from "./dom.js";
import { KIND_LABEL, SOURCE_LABEL, VERDICT_LABEL } from "./plays.js";

export function initDrawer(ctx) {
  const { store, transport } = ctx;
  const dlg = $("drawer");
  const kindEl = $("dr-kind");
  const titleEl = $("dr-title");
  const main = $("dr-main");
  const thread = $("dr-thread");
  const form = $("dr-form");
  const input = $("dr-input");
  const status = $("dr-status");
  const statusMsg = $("dr-status-msg");
  let current = null;
  let opener = null;
  let pendingRid = null;

  // ── Open / close ──────────────────────────────────────────────────────────

  function open(id, { from = null } = {}) {
    if (!store.plays.has(id)) return;
    const prev = current;
    if (prev !== id) {
      current = id;
      pendingRid = null;
      input.value = "";
      setStatus(null);
    }
    opener = from || document.activeElement;
    render();
    if (!dlg.open) dlg.show();
    if (prev && prev !== id) ctx.plays.syncPlay(prev);
    ctx.plays.syncPlay(id);
    $("dr-body").scrollTop = 0;
    dlg.focus({ preventScroll: true });
  }

  function close({ restoreFocus = true } = {}) {
    if (!dlg.open) return;
    const prev = current;
    dlg.close();
    current = null;
    if (prev) ctx.plays.syncPlay(prev);
    if (restoreFocus && opener?.isConnected) opener.focus({ preventScroll: true });
    opener = null;
  }

  const isOpen = (id) => dlg.open && (id == null || current === id);

  // ── Rendering ─────────────────────────────────────────────────────────────

  function vote(id, v) {
    transport.send("POST", "/api/collab/feedback", { play_id: id, vote: v }).catch(() => {
      /* Feedback is best-effort; an older backend without the endpoint is fine. */
    });
  }

  function metaLine(play) {
    const bits = [];
    if (play.lane) bits.push(`${play.lane} lane`);
    if (play.model) bits.push(shortModel(play.model));
    if (play.latency_ms != null) bits.push(fmtMs(play.latency_ms));
    if (play.cost_usd != null) bits.push(fmtUsdPrecise(play.cost_usd));
    return bits.join(" · ");
  }

  function bodyLines(text) {
    const lines = String(text || "").split("\n").map((l) => l.trim()).filter(Boolean);
    if (!lines.length) return null;
    const numbered = lines.length > 1 && lines.every((l) => /^\d+[.)]\s/.test(l));
    if (numbered) return h("ol", { class: "play-lines" }, lines.map((l) => h("li", { text: l.replace(/^\d+[.)]\s*/, "") })));
    if (lines.length > 1) return h("ul", { class: "play-lines" }, lines.map((l) => h("li", { text: l.replace(/^[-•]\s*/, "") })));
    return h("p", { class: "play-text", text: lines[0] });
  }

  function sourceLink(play) {
    if (!play.url) return null;
    if (isUrl(play.url)) {
      return h("a", { class: "play-link", href: play.url, target: "_blank", rel: "noopener noreferrer" },
        shortDomain(play.url), icon("external", 12), h("span", { class: "sr-only", text: " (opens in a new tab)" }));
    }
    const btn = h("button", { class: "play-link", type: "button", title: play.url }, icon("copy", 12), shortPath(play.url));
    btn.addEventListener("click", async () => {
      const ok = await copyText(play.url);
      toast(ok ? `Path copied: ${play.url}` : `Couldn't copy. Path: ${play.url}`, { kind: ok ? "info" : "error", timeout: ok ? 3000 : 8000 });
    });
    return btn;
  }

  function quoteBlock(play) {
    if (!play.quote) return null;
    const anchor = store.uttById.get(play.anchor_utterance_id);
    const who = anchor ? store.speakerName(anchor) : "";
    const show = h("button", { class: "ghost dr-show", type: "button" }, "Show in transcript");
    show.addEventListener("click", () => {
      if (!ctx.isTranscript()) ctx.setTranscript(true);
      const el = ctx.plays.elementOf(play.id)
        || document.querySelector(`.utt[data-uid="${CSS.escape(play.anchor_utterance_id || "")}"]`);
      if (el) requestAnimationFrame(() => ctx.conv.flash(el));
    });
    return h("div", { class: "dr-quote" },
      h("p", { class: "play-quote" },
        h("span", { class: "play-quote-label", text: who ? `${who} said ` : "from " }),
        h("q", { text: play.quote })),
      anchor ? show : null);
  }

  function actionButtons(play) {
    const pinned = store.isPinned(play.id);
    const v = store.ui.votes.get(play.id);
    const mk = (label, glyph, pressed, onClick) => {
      const b = h("button", { class: "ghost", type: "button", "aria-pressed": String(!!pressed) }, glyph ? icon(glyph, 14) : null, h("span", { text: label }));
      b.addEventListener("click", onClick);
      return b;
    };
    return h("div", { class: "play-actions" },
      mk(pinned ? "Pinned" : "Pin", "star", pinned, () => {
        if (store.isPinned(play.id)) store.unpin(play.id);
        else {
          const anchor = store.uttById.get(play.anchor_utterance_id);
          store.pin({
            id: play.id, type: "play", kind: play.kind, title: play.title, body: play.body, quote: play.quote,
            url: play.url, source: play.source, speaker: anchor ? store.speakerName(anchor) : "", ts: play.ts,
            anchor_utterance_id: play.anchor_utterance_id,
          });
          vote(play.id, "pin");
        }
        renderActions();
      }),
      mk("Useful", null, v === "up", () => setVote(play.id, "up")),
      mk("Not useful", null, v === "down", () => setVote(play.id, "down")),
      mk("Dismiss", "x", false, () => {
        ctx.plays.dismiss(play.id);
        vote(play.id, "dismiss");
        close();
      }));
  }

  function setVote(id, v) {
    if (store.ui.votes.get(id) === v) store.ui.votes.delete(id);
    else {
      store.ui.votes.set(id, v);
      vote(id, v);
    }
    renderActions();
  }

  function renderActions() {
    const play = store.plays.get(current);
    const host = main.querySelector(".play-actions");
    if (play && host) host.replaceWith(actionButtons(play));
  }

  function renderThread(play) {
    const answers = store.childrenOf(play.id);
    const items = answers.map((a) => {
      const lines = String(a.body || "").split("\n").map((l) => l.trim()).filter(Boolean);
      const [head, ...rest] = lines;
      return h("div", { class: "thread-item" },
        h("p", { class: "thread-q" }, icon("chevronDown", 12), h("span", { text: a.title })),
        h("div", { class: "thread-a" },
          head ? h("p", { class: "thread-a-head", text: head }) : null,
          rest.length ? h("ul", { class: "play-lines" }, rest.map((l) => h("li", { text: l }))) : null,
          h("div", { class: "play-foot" }, sourceLink(a), h("span", { class: "play-meta", text: metaLine(a) }))));
    });
    if (!answers.length) {
      thread.replaceChildren();
      return;
    }
    thread.replaceChildren(
      h("h3", { class: "thread-title", text: answers.length === 1 ? "1 follow-up" : `${answers.length} follow-ups` }),
      ...items);
  }

  function render() {
    const play = store.plays.get(current);
    if (!play) {
      close({ restoreFocus: false });
      return;
    }
    kindEl.textContent = KIND_LABEL[play.kind] || play.kind || "play";
    titleEl.textContent = play.title || "";
    const nodes = [];
    if (play.kind === "check" && play.verdict && VERDICT_LABEL[play.verdict]) {
      nodes.push(h("span", { class: `verdict verdict-${play.verdict}` }, VERDICT_LABEL[play.verdict]));
    }
    nodes.push(bodyLines(play.body));
    nodes.push(quoteBlock(play));
    const src = SOURCE_LABEL[play.source] || play.source || "";
    nodes.push(h("div", { class: "play-foot" },
      sourceLink(play),
      h("span", { class: "play-meta", text: [play.origin === "tap" ? "you asked" : "", src, metaLine(play)].filter(Boolean).join(" · ") })));
    nodes.push(actionButtons(play));
    main.replaceChildren(...nodes.filter(Boolean));
    renderThread(play);
    input.placeholder = `Ask about this ${KIND_LABEL[play.kind] || "card"}…`;
  }

  function setStatus(state, message) {
    status.hidden = !state;
    status.classList.toggle("error", state === "error");
    status.setAttribute("role", state === "error" ? "alert" : "status");
    statusMsg.textContent = message || "";
  }

  // ── Dig deeper ────────────────────────────────────────────────────────────

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const question = input.value.replace(/\s+/g, " ").trim();
    if (!question || !current) return;
    const id = current;
    setStatus("running", "Digging deeper…");
    input.value = "";
    const rid = await ctx.actions.startAct({ action: "followup", playId: id, text: question, quiet: true });
    if (current !== id) return;
    if (!rid) {
      setStatus("error", "Couldn't ask; the backend refused the request.");
      return;
    }
    pendingRid = rid;
    const known = store.acts.get(rid);
    if (known) onAct(known);
  });

  function onAct(a) {
    if (!a || a.action !== "followup" || a.request_id !== pendingRid) return;
    if (a.state === "running") setStatus("running", a.message || "Digging deeper…");
    else if (a.state === "error") setStatus("error", a.message || "That didn't work. Try again in a moment.");
    else if (a.state === "done") {
      setStatus(null);
      pendingRid = null;
    }
  }

  // ── Wiring ────────────────────────────────────────────────────────────────

  $("dr-close").addEventListener("click", () => close());
  dlg.addEventListener("cancel", (e) => {
    e.preventDefault();
    close();
  });
  store.on("act", onAct);
  store.on("play", ({ play }) => {
    if (!dlg.open) return;
    if (play.id === current || play.parent_id === current) render();
  });
  store.on("pins", () => {
    if (dlg.open) renderActions();
  });
  store.on("speaker", () => {
    if (dlg.open) render();
  });
  store.on("reset", () => {
    if (dlg.open && !store.plays.has(current)) close({ restoreFocus: false });
    else if (dlg.open) render();
  });

  return { open, close, isOpen };
}
