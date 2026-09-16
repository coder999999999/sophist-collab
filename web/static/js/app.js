// Sophist Sidekick web UI — bootstrap.
//
// One column of beats with inline play chips (docs/sidekick-plan.md §5),
// built against the frozen contract in docs/sidekick-contract.md.
// ?demo=1 swaps the REST/WS transport for js/demo.js; nothing else changes.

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
import { initTray } from "./tray.js";
import { initPartials } from "./partials.js";
import { initDiscord } from "./discord.js";
import { initDevConsole, routeDevConsoleEvent } from "./dev-console.js?v=9";

const COMPACT_KEY = "sophist:compact";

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

  initCompact(ctx);
  ctx.conv = initConversation(ctx);
  ctx.actions = initActions(ctx);
  ctx.plays = initPlays(ctx);
  ctx.catchup = initCatchup(ctx);
  ctx.capture = initCapture(ctx);
  ctx.settings = initSettings(ctx);
  ctx.topbar = initTopbar(ctx);
  ctx.headline = initHeadline(ctx);
  initTray(ctx);
  initCompactFooter(ctx);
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

// ── Compact overlay ─────────────────────────────────────────────────────────

function initCompact(ctx) {
  const p = ctx.params.get("compact");
  const on = p === "1" ? true : p === "0" ? false : storageGet(COMPACT_KEY, false) === true;
  document.body.classList.toggle("compact", on);

  ctx.setCompact = (value) => {
    document.body.classList.toggle("compact", value);
    document.body.classList.remove("show-transcript");
    storageSet(COMPACT_KEY, value);
    const url = new URL(location.href);
    url.searchParams.set("compact", value ? "1" : "0");
    history.replaceState(null, "", url);
    ctx.plays?.renderLatest();
    ctx.topbar?.renderCompact();
    syncTranscriptBtn();
    if (value) $("scroller").scrollTop = 0;
    else ctx.conv?.scrollToBottom();
  };

  ctx.setTranscript = (value) => {
    document.body.classList.toggle("show-transcript", value);
    syncTranscriptBtn();
    if (value) ctx.conv?.scrollToBottom();
    else {
      ctx.plays?.renderLatest();
      $("scroller").scrollTop = 0;
    }
  };

  function syncTranscriptBtn() {
    const btn = $("cf-transcript");
    if (!btn) return;
    const showing = document.body.classList.contains("show-transcript");
    btn.textContent = showing ? "Show plays" : "Show transcript";
    btn.setAttribute("aria-pressed", String(showing));
  }
  ctx.syncTranscriptBtn = syncTranscriptBtn;
}

function initCompactFooter(ctx) {
  const { store } = ctx;
  const respond = $("cf-respond");
  $("cf-catchup").addEventListener("click", () => {
    if (ctx.catchup.isOpen()) ctx.catchup.close();
    else ctx.catchup.openPanel();
  });
  respond.addEventListener("click", () => {
    const u = store.lastNonUserUtterance();
    if (!u) return;
    ctx.actions.startAct({ action: "respond", anchorId: u.id });
  });
  $("cf-transcript").addEventListener("click", () => {
    ctx.setTranscript(!document.body.classList.contains("show-transcript"));
  });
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

function initKeyboard(ctx) {
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || e.defaultPrevented) return;
    if (document.querySelector("dialog[open]")) return; // native dialog handles Esc
    if (isPopoverOpen()) {
      closePopover();
    } else if (ctx.catchup.isOpen()) {
      ctx.catchup.close({ restoreFocus: true });
    } else if (ctx.actions.hasSelection()) {
      window.getSelection()?.removeAllRanges();
      ctx.actions.clearSelection({ restoreFocus: true });
    } else {
      return;
    }
    e.preventDefault();
    e.stopPropagation();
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
