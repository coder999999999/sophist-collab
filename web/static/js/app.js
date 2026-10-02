// Sophist Sidekick web UI — bootstrap.
//
// Recap + live transcript with inline callouts
// (docs/superpowers/specs/2026-09-29-hangout-view-design.md), built against
// docs/sidekick-contract.md. ?demo=1 swaps the REST/WS transport for
// js/demo.js; nothing else changes.

import { $, h, isPopoverOpen, closePopover, toast } from "./dom.js";
import { createLiveTransport } from "./api.js";
import { createStore } from "./store.js";
import { initConversation } from "./beats.js";
import { initActions } from "./actions.js";
import { initPlays } from "./plays.js";
import { initCatchup } from "./catchup.js";
import { initAway } from "./away.js";
import { initWrap } from "./wrap.js";
import { initPrizes } from "./prizes.js";
import { initLineTags } from "./linetags.js";
import { initCapture } from "./capture.js";
import { initSettings } from "./settings.js";
import { initTopbar } from "./topbar.js";
import { initRecap } from "./recap.js";
import { initTray } from "./tray.js";
import { initDiscord } from "./discord.js";
import { speakingName } from "./logic/presence.js";
import { initDevConsole, routeDevConsoleEvent } from "./dev-console.js?v=10";

async function main() {
  const params = new URLSearchParams(location.search);
  const isDemo = params.get("demo") === "1";
  let transport;
  if (isDemo) {
    const { createDemoTransport } = await import("./demo.js");
    transport = await createDemoTransport(params);
  } else {
    transport = createLiveTransport();
  }

  const store = createStore();
  const ctx = { transport, store, params, isDemo, forceInitial: false };

  ctx.conv = initConversation(ctx);
  // After the transcript, so its repaints run after the transcript's own.
  ctx.lineTags = initLineTags(ctx);
  ctx.actions = initActions(ctx);
  ctx.plays = initPlays(ctx);
  ctx.catchup = initCatchup(ctx);
  initAway(ctx);
  ctx.wrap = initWrap(ctx);
  ctx.prizes = initPrizes(ctx);
  ctx.capture = initCapture(ctx);
  ctx.settings = initSettings(ctx);
  ctx.discord = initDiscord(ctx);
  ctx.speakingName = () => speakingName(ctx.discord?.state()?.members);
  // A Discord roster means speaking flags are trustworthy enough to gate
  // where a live partial goes (logic/transcript.js partialPlacement).
  ctx.rosterKnown = () => (ctx.discord?.state()?.members?.length || 0) > 0;
  ctx.topbar = initTopbar(ctx);
  ctx.recap = initRecap(ctx);
  ctx.tray = initTray(ctx);
  initToolbar(ctx);
  initKeyboard(ctx);
  if (isDemo) initDemoStrip(ctx);
  initDevConsole();

  store.on("error", (d) => {
    if (d?.message) toast(d.source ? `${d.source}: ${d.message}` : d.message, { kind: "error", timeout: 12000 });
  });

  let initial = true;
  let buffer = null;
  let generation = 0;

  transport.connect({
    async onOpen() {
      const gen = ++generation;
      buffer = [];
      store.rebuilding = true;
      store.setConnection("open");
      const snap = await fetchSnapshot(transport);
      if (gen !== generation) return; // a newer reconnect superseded this one
      snap.initial = initial || ctx.forceInitial;
      initial = false;
      ctx.forceInitial = false;
      store.reset(snap);
      store.rebuilding = false;
      const pending = buffer;
      buffer = null;
      for (const [topic, data] of pending) store.apply(topic, data);
    },
    onEvent(topic, data) {
      try { routeDevConsoleEvent(topic, data); } catch { /* console tabs are optional */ }
      try { ctx.discord.handle(topic, data); } catch { /* presence is cosmetic */ }
      if (topic === "transcript.partial") {
        if (!buffer) ctx.conv.partial(data || {});
        return;
      }
      if (buffer) buffer.push([topic, data]);
      else store.apply(topic, data);
    },
    onClose() {
      store.setConnection("closed");
    },
  });

  ctx.capture.loadDevices();
}

async function fetchSnapshot(transport) {
  const [state, utts, plays, topic, settings, ledger, goal, wrap, prizes] = await Promise.all([
    transport.get("/api/state"),
    transport.get("/api/collab/utterances?limit=300"),
    transport.get("/api/collab/plays?limit=50"),
    transport.get("/api/collab/topic"),
    transport.get("/api/brain/settings"),
    transport.get("/api/brain/ledger"),
    transport.get("/api/collab/goal"),
    transport.get("/api/collab/wrap"),
    transport.get("/api/collab/prizes"),
  ]);
  const legacy = state?.collab || null;
  return {
    capture: state?.capture || null,
    topic: topic?.topic ? topic : state?.topic || null,
    topics: Array.isArray(state?.topics) ? state.topics : undefined,
    utterances: Array.isArray(utts?.utterances) ? utts.utterances : [],
    plays: Array.isArray(plays?.plays) ? plays.plays : [],
    settings: settings && settings.fast ? settings : null,
    ledger: ledger && ledger.totals ? ledger : null,
    wrap: wrap && Array.isArray(wrap.highlights) ? wrap : null,
    prizes: prizes && Array.isArray(prizes.prizes) ? prizes : null,
    goal: goal || (legacy ? { text: legacy.text || "", mode_override: legacy.mode_override ?? null, chattiness: legacy.chattiness || "normal", tone_override: legacy.tone_override ?? null } : null),
  };
}

function initToolbar(ctx) {
  const { store } = ctx;
  const respond = $("tb-respond");
  const form = $("tb-lookup");
  const input = $("tb-lookup-input");
  $("tb-catchup").addEventListener("click", () => {
    if (ctx.catchup.isOpen()) ctx.catchup.close();
    else ctx.catchup.openPanel();
  });
  // A selected line → chime in on that line; nothing selected → on the topic.
  // The button reads "Drafting…" until that request finishes.
  const idleLabel = respond.textContent;
  let pending = null; // "starting", then the request id
  let pendingTimer = null;
  const settle = () => {
    pending = null;
    clearTimeout(pendingTimer);
    respond.removeAttribute("aria-busy");
    respond.style.minWidth = "";
    respond.textContent = idleLabel;
  };
  const finished = (a) => a && a.state !== "running";
  respond.addEventListener("click", async () => {
    if (pending || !store.lastNonUserUtterance()) return;
    pending = "starting";
    respond.style.minWidth = `${respond.offsetWidth}px`; // no jump when the label shortens
    respond.setAttribute("aria-busy", "true");
    respond.textContent = "Drafting…";
    pendingTimer = setTimeout(settle, 90_000); // never stuck if the done event is lost
    const rid = await (ctx.actions.hasSelection() ? ctx.actions.run("respond") : ctx.actions.startAct({ action: "respond" }));
    if (!rid || finished(store.acts.get(rid))) settle();
    else pending = rid;
  });
  store.on("act", (a) => { if (a.request_id === pending && finished(a)) settle(); });
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const text = input.value.replace(/\s+/g, " ").trim();
    if (!text) return;
    const latest = store.utterances[store.utterances.length - 1];
    ctx.actions.startAct({ action: "lookup", anchorId: latest?.id || null, text });
    input.value = "";
  });
  const sync = () => {
    const u = store.lastNonUserUtterance();
    const who = ctx.actions.selectedSpeaker();
    respond.disabled = !u;
    respond.title = !u ? "Nobody else has spoken yet"
      : who ? `Help me chime in on ${who === "You" ? "your" : `${who}'s`} line (r)`
      : "Help me chime in on the topic (r)";
  };
  store.on("utterance", sync);
  store.on("selection", sync);
  store.on("reset", () => { settle(); sync(); });
  sync();
}

// ── Keyboard ────────────────────────────────────────────────────────────────
// Esc unwinds whatever is open. Elsewhere, single keys drive the stream:
// j/k move through callouts, Enter opens one, / focuses the box,
// c = Catch me up, r = Help me chime in (on the selected line, else the
// topic). Never while typing.

function initKeyboard(ctx) {
  const typing = (el) => !!el?.closest?.("input, textarea, select, [contenteditable]");

  function moveCard(delta) {
    const rows = [...document.querySelectorAll("#spine .callout-focus, #spine .term")];
    if (!rows.length) return false;
    const i = rows.indexOf(document.activeElement);
    const next = i < 0 ? (delta > 0 ? 0 : rows.length - 1) : Math.max(0, Math.min(rows.length - 1, i + delta));
    rows[next].focus({ preventScroll: true });
    rows[next].scrollIntoView({ block: "nearest" });
    return true;
  }

  document.addEventListener("keydown", (e) => {
    if (e.defaultPrevented) return;
    if (e.key === "Escape") {
      if (document.querySelector("dialog[open]")) return; // native modal handles Esc
      if (isPopoverOpen()) {
        closePopover();
      } else if (ctx.plays.closeOpen()) {
        /* an in-place detail closed */
      } else if (ctx.catchup.isOpen()) {
        ctx.catchup.close({ restoreFocus: true });
      } else if (ctx.actions.hasSelection()) {
        window.getSelection()?.removeAllRanges();
        ctx.actions.clearSelection({ restoreFocus: true });
      } else if (typing(document.activeElement)) {
        document.activeElement.blur();
      } else {
        return;
      }
      e.preventDefault();
      e.stopPropagation();
      return;
    }
    if (e.ctrlKey || e.metaKey || e.altKey || typing(e.target)) return;
    if (document.querySelector("dialog[open]") || isPopoverOpen()) return;
    let handled = true;
    switch (e.key) {
      case "j":
        handled = moveCard(1);
        break;
      case "k":
        handled = moveCard(-1);
        break;
      case "/":
        $("tb-lookup-input").focus();
        break;
      case "c":
        $("tb-catchup").click();
        break;
      case "r":
        if ($("tb-respond").disabled) return;
        $("tb-respond").click();
        break;
      default:
        handled = false;
    }
    if (handled) e.preventDefault();
  });
}

// ── Demo strip ──────────────────────────────────────────────────────────────

function initDemoStrip(ctx) {
  const strip = $("demo-strip");
  const demo = ctx.transport.demo;
  const restart = h("button", { class: "demo-btn", type: "button" }, "Restart");
  const join = h("button", { class: "demo-btn", type: "button" }, "Join mid-call");
  restart.addEventListener("click", () => demo.restart());
  join.addEventListener("click", () => {
    ctx.forceInitial = true;
    demo.joinMidCall();
  });
  strip.replaceChildren(
    h("span", { class: "demo-tag", text: "demo" }),
    h("span", { class: "demo-text", text: `${demo.title} · scripted, ${demo.speed}× speed, loops` }),
    restart, join);
  strip.hidden = false;
  document.title = "Sophist Sidekick · demo";
}

main().catch((err) => {
  console.error("Sophist UI failed to start", err);
  const host = $("fatal");
  if (host) {
    host.hidden = false;
    host.textContent = `The UI failed to start: ${err.message}. Reload the page; if it keeps happening, check the terminal running sophist.`;
  }
});
