// Sophist Sidekick web UI — bootstrap.
//
// Headline + a stream of plays, with the transcript one tap away
// (docs/stream-plan.md), built against the contract in
// docs/sidekick-contract.md. ?demo=1 swaps the REST/WS transport for
// js/demo.js; nothing else changes. ?transcript=1 opens on the transcript.

import { $, h, isPopoverOpen, closePopover, storageGet, storageSet, toast } from "./dom.js";
import { createLiveTransport } from "./api.js";
import { createStore } from "./store.js";
import { initConversation } from "./beats.js";
import { initActions } from "./actions.js";
import { initPlays } from "./plays.js";
import { initCatchup } from "./catchup.js";
import { initCapture } from "./capture.js";
import { initSettings } from "./settings.js";
import { initTopbar } from "./topbar.js";
import { initHeadline } from "./headline.js";
import { initDrawer } from "./drawer.js";
import { initTray } from "./tray.js";
import { initPartials } from "./partials.js";
import { initDiscord } from "./discord.js";
import { initDevConsole, routeDevConsoleEvent } from "./dev-console.js?v=9";

const TRANSCRIPT_KEY = "sophist:transcript";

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

  initView(ctx);
  ctx.conv = initConversation(ctx);
  ctx.actions = initActions(ctx);
  ctx.plays = initPlays(ctx);
  ctx.drawer = initDrawer(ctx);
  ctx.catchup = initCatchup(ctx);
  ctx.capture = initCapture(ctx);
  ctx.settings = initSettings(ctx);
  ctx.topbar = initTopbar(ctx);
  ctx.headline = initHeadline(ctx);
  initTray(ctx);
  initToolbar(ctx);
  initKeyboard(ctx);
  if (isDemo) initDemoStrip(ctx);
  initDevConsole();
  const partials = initPartials();
  const discord = initDiscord(ctx);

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
      try { partials.handle(topic, data); } catch { /* live lines are cosmetic */ }
      try { discord.handle(topic, data); } catch { /* chip is cosmetic */ }
      if (topic === "transcript.partial") return;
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
  const [state, utts, plays, topic, settings, ledger, goal] = await Promise.all([
    transport.get("/api/state"),
    transport.get("/api/collab/utterances?limit=300"),
    transport.get("/api/collab/plays?limit=50"),
    transport.get("/api/collab/topic"),
    transport.get("/api/brain/settings"),
    transport.get("/api/brain/ledger"),
    transport.get("/api/collab/goal"),
  ]);
  const legacy = state?.collab || null;
  return {
    capture: state?.capture || null,
    topic: topic?.topic ? topic : state?.topic || null,
    utterances: Array.isArray(utts?.utterances) ? utts.utterances : [],
    plays: Array.isArray(plays?.plays) ? plays.plays : [],
    settings: settings && settings.fast ? settings : null,
    ledger: ledger && ledger.totals ? ledger : null,
    goal: goal || (legacy ? { text: legacy.text || "", mode_override: legacy.mode_override ?? null, chattiness: legacy.chattiness || "normal" } : null),
  };
}

// ── View: stream (default) or transcript ────────────────────────────────────

function initView(ctx) {
  const p = ctx.params.get("transcript");
  const on = p === "1" ? true : p === "0" ? false : storageGet(TRANSCRIPT_KEY, false) === true;
  document.body.classList.toggle("show-transcript", on);

  ctx.isTranscript = () => document.body.classList.contains("show-transcript");
  ctx.setTranscript = (value) => {
    document.body.classList.toggle("show-transcript", value);
    storageSet(TRANSCRIPT_KEY, value);
    syncTranscriptBtn();
    if (value) ctx.conv?.scrollToBottom();
    else {
      ctx.plays?.renderStream();
      $("scroller").scrollTop = 0;
    }
  };

  function syncTranscriptBtn() {
    const btn = $("tb-transcript");
    const showing = ctx.isTranscript();
    btn.textContent = showing ? "Plays" : "Transcript";
    btn.setAttribute("aria-pressed", String(showing));
    btn.title = showing ? "Back to the plays" : "Show the transcript";
  }
  ctx.syncTranscriptBtn = syncTranscriptBtn;
}

function initToolbar(ctx) {
  const { store } = ctx;
  const respond = $("tb-respond");
  const form = $("tb-lookup");
  const input = $("tb-lookup-input");
  $("tb-catchup").addEventListener("click", () => {
    if (ctx.catchup.isOpen()) ctx.catchup.close();
    else {
      if (ctx.isTranscript()) ctx.conv.jumpToLive();
      else $("scroller").scrollTop = 0;
      ctx.catchup.openPanel();
    }
  });
  respond.addEventListener("click", () => {
    const u = store.lastNonUserUtterance();
    if (!u) return;
    ctx.actions.startAct({ action: "respond", anchorId: u.id });
  });
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const text = input.value.replace(/\s+/g, " ").trim();
    if (!text) return;
    const latest = store.utterances[store.utterances.length - 1];
    ctx.actions.startAct({ action: "lookup", anchorId: latest?.id || null, text });
    input.value = "";
    if (!ctx.isTranscript()) $("scroller").scrollTop = 0;
  });
  $("tb-transcript").addEventListener("click", () => ctx.setTranscript(!ctx.isTranscript()));
  const sync = () => {
    const u = store.lastNonUserUtterance();
    respond.disabled = !u;
    respond.title = u ? `Help me respond to ${store.speakerName(u)}: "${u.text.slice(0, 60)}"` : "Nobody else has spoken yet";
  };
  store.on("utterance", sync);
  store.on("reset", sync);
  ctx.syncTranscriptBtn();
  sync();
}

// ── Keyboard ────────────────────────────────────────────────────────────────
// Esc unwinds whatever is open. Elsewhere, single keys drive the stream:
// j/k or ↑/↓ move through cards, Enter opens one, / focuses Look up,
// c = Catch me up, r = Help me respond, t = Transcript. Never while typing.

function initKeyboard(ctx) {
  const typing = (el) => !!el?.closest?.("input, textarea, select, [contenteditable]");

  function moveCard(delta) {
    const rows = [...document.querySelectorAll("#stream-list .play-row")];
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
      if (document.querySelector("dialog[open]:not(.drawer)")) return; // native modal handles Esc
      if (isPopoverOpen()) {
        closePopover();
      } else if (ctx.drawer.isOpen()) {
        ctx.drawer.close();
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
    if (document.querySelector("dialog[open]:not(.drawer)") || isPopoverOpen()) return;
    let handled = true;
    switch (e.key) {
      case "j": case "ArrowDown":
        if (ctx.isTranscript()) return;
        handled = moveCard(1);
        break;
      case "k": case "ArrowUp":
        if (ctx.isTranscript()) return;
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
      case "t":
        $("tb-transcript").click();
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
