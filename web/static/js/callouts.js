// DOM for one callout. Looks come from logic/callouts.js; plays.js decides
// placement and which card is open. Everything a play has to show (its
// sources, the line it answers, follow-up answers, the ask box) opens
// in place under the callout: there is no side panel.

import { h, icon, copyText, toast, fmtClock, fmtMs, fmtUsdPrecise, shortModel, isUrl, shortDomain, shortPath } from "./dom.js";
import { stripYouCould, sayLabel, sayWhy, splitLines, RIFF_PROMPT } from "./logic/callouts.js";

// Local copy: importing plays.js here would make a cycle (plays imports us).
const SOURCE_LABEL = { notes: "notes", web: "web", wikipedia: "Wikipedia" };
const VERDICT_LABEL = { supports: "Supports", contradicts: "Contradicts", unclear: "Unclear" };
const SAY_LOOKS = new Set(["suggest", "angle"]);

function sourceText(play) {
  return play.source && play.source !== "model" ? SOURCE_LABEL[play.source] || play.source : "";
}

function metaLine(play) {
  const bits = [];
  if (play.origin === "tap") bits.push("you asked");
  const src = sourceText(play);
  if (src) bits.push(src);
  if (play.model) bits.push(shortModel(play.model));
  if (play.latency_ms != null) bits.push(fmtMs(play.latency_ms));
  if (play.cost_usd) bits.push(fmtUsdPrecise(play.cost_usd));
  return bits.join(" · ");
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

function linesBlock(text, cls = "play-lines") {
  const { numbered, lines } = splitLines(text);
  if (!lines.length) return null;
  if (lines.length === 1) return h("p", { class: "play-text", text: lines[0] });
  return h(numbered ? "ol" : "ul", { class: cls }, lines.map((l) => h("li", { text: l })));
}

function quoteBlock(play, ctx) {
  if (!play.quote) return null;
  const { store } = ctx;
  const anchor = store.uttById.get(play.anchor_utterance_id);
  const who = anchor ? store.speakerName(anchor) : "";
  const q = h("q", { text: play.quote });
  let node = q;
  if (anchor) {
    node = h("button", { class: "play-quote-jump", type: "button", title: "Show in conversation" }, q);
    node.addEventListener("click", () => {
      const el = document.querySelector(`.utt[data-uid="${CSS.escape(play.anchor_utterance_id || "")}"]`);
      if (el) requestAnimationFrame(() => ctx.conv.flash(el));
    });
  }
  return h("p", { class: "play-quote" }, h("span", { class: "play-quote-label", text: who ? `${who} said ` : "from " }), node);
}

// The in-place detail under a callout: sources, the line it answers,
// follow-up answers, an ask box and the feedback buttons.
function buildDetail(play, ctx, view) {
  const { store, transport } = ctx;
  const root = h("div", { class: "play-detail", hidden: true });
  const thread = h("div", { class: "thread" });
  const status = h("p", { class: "act-line play-status", role: "status", hidden: true }, h("span", { class: "act-dot", "aria-hidden": "true" }), h("span", { class: "play-status-msg" }));
  const input = h("input", { type: "text", placeholder: "Ask about this…", "aria-label": "Ask a follow-up about this", autocomplete: "off", maxlength: "200", enterkeyhint: "send" });
  const form = h("form", { class: "dig" }, input, h("button", { class: "btn btn-quiet", type: "submit" }, "Ask"));
  const foot = h("div", { class: "play-foot" });
  const votes = h("div", { class: "play-actions" });
  let pendingRid = null;

  function vote(v) {
    transport.send("POST", "/api/collab/feedback", { play_id: play.id, vote: v }).catch(() => {
      /* Feedback is best-effort; an older backend without the endpoint is fine. */
    });
  }

  function setStatus(state, message) {
    status.hidden = !state;
    status.classList.toggle("error", state === "error");
    status.setAttribute("role", state === "error" ? "alert" : "status");
    status.querySelector(".play-status-msg").textContent = message || "";
  }

  async function ask(question, verb) {
    if (!question) return;
    setStatus("running", `${verb}…`);
    view.openDetail();
    const rid = await ctx.actions.startAct({ action: "followup", playId: play.id, text: question, quiet: true });
    if (!rid) {
      setStatus("error", "Couldn't ask; the backend refused the request.");
      return;
    }
    pendingRid = rid;
    const known = store.acts.get(rid);
    if (known) onAct(known);
  }

  function onAct(a) {
    if (!a || a.action !== "followup" || a.request_id !== pendingRid) return;
    if (a.state === "running") setStatus("running", a.message || "Thinking…");
    else if (a.state === "error") setStatus("error", a.message || "That didn't work. Try again in a moment.");
    else if (a.state === "done") {
      setStatus(null);
      pendingRid = null;
    }
  }

  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const q = input.value.replace(/\s+/g, " ").trim();
    input.value = "";
    ask(q, "Thinking");
  });

  function renderVotes() {
    const pinned = store.isPinned(play.id);
    const v = store.ui.votes.get(play.id);
    const mk = (label, glyph, pressed, onClick) => {
      const b = h("button", { class: "ghost", type: "button", "aria-pressed": String(!!pressed) }, glyph ? icon(glyph, 14) : null, h("span", { text: label }));
      b.addEventListener("click", onClick);
      return b;
    };
    const setVote = (val) => {
      if (store.ui.votes.get(play.id) === val) store.ui.votes.delete(play.id);
      else {
        store.ui.votes.set(play.id, val);
        vote(val);
      }
      renderVotes();
    };
    votes.replaceChildren(
      mk(pinned ? "Pinned" : "Pin", "star", pinned, () => {
        if (store.isPinned(play.id)) store.unpin(play.id);
        else {
          const anchor = store.uttById.get(play.anchor_utterance_id);
          store.pin({
            id: play.id, type: "play", kind: play.kind, title: play.title, body: play.body, quote: play.quote,
            url: play.url, source: play.source, speaker: anchor ? store.speakerName(anchor) : "", ts: play.ts,
            anchor_utterance_id: play.anchor_utterance_id,
          });
          vote("pin");
        }
        renderVotes();
      }),
      mk("Useful", null, v === "up", () => setVote("up")),
      mk("Not useful", null, v === "down", () => setVote("down")));
  }

  function renderThread() {
    const answers = store.childrenOf(play.id);
    thread.replaceChildren(...answers.map((a) => {
      const { lines } = splitLines(store.resolveText(a.body));
      const [head, ...rest] = lines;
      const q = a.title === RIFF_PROMPT ? "Another way to say it" : store.resolveText(a.title);
      return h("div", { class: "thread-item" },
        h("p", { class: "thread-q" }, icon("chevronDown", 12), h("span", { text: q })),
        h("div", { class: "thread-a" },
          head ? h("p", { class: "thread-a-head", text: head }) : null,
          rest.length ? h("ul", { class: "play-lines" }, rest.map((l) => h("li", { text: l }))) : null,
          h("div", { class: "play-foot" }, sourceLink(a), h("span", { class: "play-meta", text: metaLine(a) }))));
    }));
  }

  function render({ body = true } = {}) {
    const nodes = [];
    if (play.kind === "check" && play.verdict && VERDICT_LABEL[play.verdict]) {
      nodes.push(h("span", { class: `verdict verdict-${play.verdict}` }, VERDICT_LABEL[play.verdict]));
    }
    if (body) nodes.push(linesBlock(store.resolveText(play.body)));
    nodes.push(quoteBlock(play, ctx));
    foot.replaceChildren(...[sourceLink(play), h("span", { class: "play-meta", text: metaLine(play) })].filter(Boolean));
    nodes.push(foot);
    renderThread();
    nodes.push(thread, status, form, votes);
    renderVotes();
    root.replaceChildren(...nodes.filter(Boolean));
  }

  return { root, input, render, renderThread, renderVotes, ask, onAct };
}

export function buildCallout(play, look, ctx, { expanded = false, onToggle, onAnother } = {}) {
  const { store } = ctx;
  const anchor = store.uttById.get(play.anchor_utterance_id);
  const anchorName = anchor ? store.speakerName(anchor) : "";
  const title = store.resolveText(play.title);
  const root = h("div", { class: `callout callout-${look}`, dataset: { callout: look, playId: play.id } });
  const view = { root, look, setExpanded() {}, isDetailOpen: () => false };

  if (look === "earlier") {
    const q = (play.quote || "").toLowerCase();
    const hit = q ? store.utterances.find((u) => u.text.toLowerCase().includes(q)) : null;
    const line = h("p", { class: "callout-line" }, title);
    if (hit && hit.id !== play.anchor_utterance_id) {
      const at = h("button", { class: "callout-link callout-focus", type: "button" }, `at ${fmtClock(hit.timestamp)}`);
      at.addEventListener("click", () => ctx.conv.flash(document.querySelector(`.utt[data-uid="${CSS.escape(hit.id)}"]`)));
      line.append(" ", at);
    }
    root.append(line);
    return view;
  }

  // Every other look has an in-place detail; the toggle lives on the look.
  let detailOpen = false;
  let detail = null;
  let toggleBtn = null;
  const isSay = SAY_LOOKS.has(look);
  const why = sayWhy(play);
  const { lines } = splitLines(play.body);
  const multi = play.kind === "scaffold" && lines.length > 1;

  function ensureDetail() {
    if (!detail) {
      detail = buildDetail(play, ctx, view);
      // The card already shows a why or the scaffold lines; don't repeat them.
      detail.render({ body: !isSay || (!why && !multi) });
      root.append(detail.root);
    }
    return detail;
  }

  view.isDetailOpen = () => detailOpen;
  view.openDetail = ({ focus = false } = {}) => {
    if (detailOpen) return;
    ctx.conv.mutate(() => {
      ensureDetail().root.hidden = false;
      detailOpen = true;
      root.classList.add("open");
      toggleBtn?.setAttribute("aria-expanded", "true");
    });
    if (focus) detail.input.focus({ preventScroll: true });
  };
  view.closeDetail = () => {
    if (!detailOpen) return;
    ctx.conv.mutate(() => {
      if (detail) detail.root.hidden = true;
      detailOpen = false;
      root.classList.remove("open");
      toggleBtn?.setAttribute("aria-expanded", "false");
    });
    toggleBtn?.focus({ preventScroll: true });
  };
  view.toggleDetail = () => (detailOpen ? view.closeDetail() : view.openDetail());
  view.refresh = () => {
    if (!detail) return;
    ctx.conv.mutate(() => detail.renderThread());
  };
  view.refreshVotes = () => detail?.renderVotes();
  view.onAct = (a) => detail?.onAct(a);

  if (look === "term") {
    const src = sourceText(play);
    toggleBtn = h("button", { class: "btn btn-quiet callout-focus callout-more", type: "button", "aria-expanded": "false", onClick: () => view.toggleDetail() }, "More");
    root.append(
      h("p", { class: "callout-gloss" }, h("b", { text: play.quote }), `: ${title}`),
      src ? h("span", { class: "callout-src", text: src }) : null,
      toggleBtn);
    return view;
  }

  if (look === "away") {
    toggleBtn = h("button", { class: "btn btn-primary callout-focus", type: "button", "aria-expanded": "false", onClick: () => view.toggleDetail() }, "Read");
    root.append(h("p", { class: "callout-line", text: title }), toggleBtn);
    return view;
  }

  if (look === "quiet") {
    toggleBtn = h("button", { class: "callout-row callout-focus", type: "button", "aria-expanded": "false" },
      h("span", { class: "callout-row-text", text: title }),
      sourceText(play) ? h("span", { class: "callout-src", text: sourceText(play) }) : null,
      icon("chevronDown", 12, "callout-chev"));
    toggleBtn.addEventListener("click", () => view.toggleDetail());
    root.append(toggleBtn);
    return view;
  }

  // suggest / angle: a "say it" card. The line reads as something you'd
  // say; the why sits under it in gray. One-line folded state.
  const label = sayLabel(play, anchorName);
  const text = multi ? title : stripYouCould(title);
  const when = anchor && anchorName ? ` · ${anchorName}, ${fmtClock(anchor.timestamp)}` : "";
  const head = h("button", { class: "callout-head callout-focus", type: "button", "aria-expanded": String(expanded) },
    h("span", { class: "callout-label", text: label }),
    h("span", { class: "callout-why", text: expanded ? when : ` · ${text}` }));
  head.addEventListener("click", () => onToggle?.(play.id));

  let body;
  if (multi) {
    body = h("div", { class: "say-multi" },
      h("p", { class: "say-lead", text: text }),
      h("ol", { class: "say-lines" }, lines.map((l) => {
        const line = stripYouCould(l);
        const b = h("button", { class: "say-line", type: "button", title: "Copy this line" }, h("span", { class: "say-mark", "aria-hidden": "true", text: "“" }), line);
        b.addEventListener("click", async () => toast((await copyText(line)) ? "Copied" : "Couldn't copy", { timeout: 1500 }));
        return h("li", null, b);
      })));
  } else {
    body = h("div", { class: "say" },
      h("p", { class: "callout-text" }, h("span", { class: "say-mark", "aria-hidden": "true", text: "“" }), text),
      why ? h("p", { class: "say-why", text: why }) : null);
  }

  const copyAll = multi ? lines.map(stripYouCould).join("\n") : text;
  const copy = h("button", { class: "btn btn-quiet", type: "button" }, "Copy");
  copy.addEventListener("click", async () => toast((await copyText(copyAll)) ? "Copied" : "Couldn't copy", { timeout: 1500 }));
  const riff = h("button", { class: "btn btn-quiet", type: "button", title: "Same point, another way to say it" }, "Riff");
  riff.addEventListener("click", () => ensureDetail().ask(RIFF_PROMPT, "Riffing"));
  const another = h("button", { class: "btn btn-quiet", type: "button", onClick: () => onAnother?.(play.id) }, "Another");
  toggleBtn = h("button", { class: "btn btn-quiet", type: "button", "aria-expanded": "false" }, "Ask");
  toggleBtn.addEventListener("click", () => (detailOpen ? view.closeDetail() : view.openDetail({ focus: true })));
  const dismiss = h("button", { class: "btn btn-quiet callout-dismiss", type: "button", onClick: () => ctx.plays.dismiss(play.id) }, "Dismiss");
  root.append(head, body, h("div", { class: "callout-actions" }, copy, riff, another, toggleBtn, dismiss));
  view.setExpanded = (on) => {
    root.classList.toggle("folded", !on);
    head.setAttribute("aria-expanded", String(on));
    head.querySelector(".callout-why").textContent = on ? when : ` · ${text}`;
    if (!on) view.closeDetail();
  };
  view.setExpanded(expanded);
  return view;
}
