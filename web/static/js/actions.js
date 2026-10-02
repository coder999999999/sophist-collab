// Tap-to-work: select a beat (or text inside it) → action bar → POST
// /api/brain/act → brain.act_state "running" line under the beat until done.

import { $, h, icon, snippet, shortModel, toast } from "./dom.js";

const ACTIONS = [
  { id: "lookup", label: "Look up" },
  { id: "fact_check", label: "Fact-check" },
  { id: "respond", label: "Chime in" },
  { id: "explain", label: "Explain" },
  { id: "pin", label: "Pin" },
];

export function initActions(ctx) {
  const { store, conv, transport } = ctx;
  const spine = $("spine");
  let selected = null; // beat id
  let selText = null;
  let selUttId = null;
  let localSeq = 0;
  const lines = new Map(); // request id (or local id) → line
  const homes = new Map(); // request id → beat id chosen when the request was sent

  // ── Action bar (single instance, moved between beats) ─────────────────────

  const note = h("span", { class: "actionbar-note" });
  const bar = h("div", { class: "actionbar", role: "toolbar", "aria-label": "Work on this line" });
  for (const a of ACTIONS) {
    const b = h("button", { class: `act act-${a.id}`, type: "button", dataset: { action: a.id } }, a.label);
    // Keep any text selection alive when a button is pressed with a mouse.
    b.addEventListener("mousedown", (e) => e.preventDefault());
    b.addEventListener("click", () => run(a.id));
    bar.append(b);
  }
  bar.append(note);
  bar.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
    const btns = [...bar.querySelectorAll("button")];
    const i = btns.indexOf(document.activeElement);
    if (i < 0) return;
    e.preventDefault();
    btns[(i + (e.key === "ArrowRight" ? 1 : btns.length - 1)) % btns.length].focus();
  });

  function updateNote() {
    note.textContent = selText ? `“${snippet(selText, 44)}”` : "";
  }

  function select(beatId, { uttId = null, keepText = false } = {}) {
    if (selected && selected !== beatId) conv.getParts(selected)?.el.classList.remove("selected");
    const p = conv.getParts(beatId);
    if (!p) return;
    selected = beatId;
    selUttId = uttId;
    if (!keepText) selText = null;
    p.el.classList.add("selected");
    conv.keepBottom(() => p.work.prepend(bar));
    updateNote();
    if (!conv.isAtBottom()) bar.scrollIntoView({ block: "nearest", behavior: "smooth" });
    store.emit("selection", beatId);
  }

  function clearSelection({ restoreFocus = false } = {}) {
    if (!selected) return;
    const p = conv.getParts(selected);
    const hadFocus = bar.contains(document.activeElement);
    p?.el.classList.remove("selected");
    conv.mutate(() => bar.remove());
    selected = null;
    selText = null;
    selUttId = null;
    if ((restoreFocus || hadFocus) && p) p.text.focus({ preventScroll: true });
    store.emit("selection", null);
  }

  function captureSelection(textEl) {
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || !textEl.contains(sel.anchorNode) || !textEl.contains(sel.focusNode)) return false;
    const text = sel.toString().replace(/\s+/g, " ").trim();
    if (!text) return false;
    selText = text.slice(0, 500);
    const node = sel.anchorNode.nodeType === Node.TEXT_NODE ? sel.anchorNode.parentElement : sel.anchorNode;
    selUttId = node?.closest?.(".utt")?.dataset.uid || selUttId;
    return true;
  }

  spine.addEventListener("click", (e) => {
    if (e.target.closest(".term")) return; // a term opens its gloss, not the action bar
    const textEl = e.target.closest(".beat-text");
    if (!textEl) return;
    const beatId = textEl.closest(".beat")?.dataset.beatId;
    if (!beatId) return;
    const uttId = e.target.closest(".utt")?.dataset.uid || null;
    const sel = window.getSelection();
    if (sel && !sel.isCollapsed && textEl.contains(sel.anchorNode)) {
      if (selected !== beatId) select(beatId, { uttId });
      captureSelection(textEl);
      updateNote();
      return;
    }
    if (selected === beatId) clearSelection();
    else select(beatId, { uttId });
  });

  spine.addEventListener("keydown", (e) => {
    if (!e.target.classList?.contains("beat-text")) return;
    if (e.key !== "Enter" && e.key !== " ") return;
    e.preventDefault();
    const beatId = e.target.closest(".beat")?.dataset.beatId;
    if (!beatId) return;
    if (selected === beatId) clearSelection({ restoreFocus: true });
    else {
      select(beatId);
      bar.querySelector("button")?.focus({ preventScroll: true });
    }
  });

  document.addEventListener("selectionchange", () => {
    if (!selected) return;
    const p = conv.getParts(selected);
    if (p && captureSelection(p.text)) updateNote();
  });

  // The line an action on the selection works on: the tapped utterance, else
  // the beat's last one.
  function selectedAnchorId() {
    const beat = selected && store.beatById.get(selected);
    if (!beat) return null;
    return selUttId && beat.uttIds.includes(selUttId) ? selUttId : beat.uttIds[beat.uttIds.length - 1];
  }

  // Resolves to the request id (null for pin or a refused request).
  async function run(action) {
    const anchorId = selectedAnchorId();
    if (!anchorId) return null;
    const beat = store.beatById.get(selected);
    const text = selText;
    const beatId = selected;
    const viaKeyboard = bar.contains(document.activeElement);
    if (action === "pin") {
      const full = beat.uttIds.map((id) => store.uttById.get(id)?.text || "").join(" ");
      const quote = text || full;
      const u = store.uttById.get(anchorId);
      store.pin({
        id: `q-${anchorId}-${quote.length}-${quote.slice(0, 12)}`, type: "quote", speaker: store.speakerName(u),
        text: quote, anchor_utterance_id: anchorId, ts: u?.timestamp,
      });
      toast("Line pinned");
    }
    const started = action === "pin" ? null : startAct({ action, anchorId, text, beatId });
    window.getSelection()?.removeAllRanges();
    clearSelection({ restoreFocus: viaKeyboard });
    return started;
  }

  // ── Running / error lines ─────────────────────────────────────────────────

  function actionVerb(action) {
    return { lookup: "Looking up", fact_check: "Fact-checking", respond: "Drafting ways to chime in", explain: "Explaining", catch_up: "Catching you up" }[action] || "Working";
  }

  function lineHome(beatId) {
    const p = beatId && conv.getParts(beatId);
    return p ? p.work : null;
  }

  function makeLine(key, beatId) {
    const els = [];
    const line = { key, els, timer: null };
    const mk = () => {
      const msg = h("span", { class: "act-msg" });
      const close = h("button", { class: "act-x", type: "button", "aria-label": "Dismiss message", hidden: true }, icon("x", 12));
      const el = h("div", { class: "act-line", role: "status" }, h("span", { class: "act-dot", "aria-hidden": "true" }), msg, close);
      close.addEventListener("click", () => removeLine(line.key));
      return { el, msg, close };
    };
    const beat = beatId && store.beatById.get(beatId);
    if (beat) store.sealBeatOf(beat.uttIds[beat.uttIds.length - 1]);
    const home = lineHome(beatId);
    if (home) {
      const a = mk();
      conv.keepBottom(() => home.append(a.el));
      els.push(a);
    }
    lines.set(key, line);
    return line;
  }

  function setLine(line, state, message) {
    clearTimeout(line.timer);
    for (const e of line.els) {
      e.el.classList.toggle("error", state === "error");
      e.el.classList.toggle("done", state === "done");
      e.el.setAttribute("role", state === "error" ? "alert" : "status");
      e.msg.textContent = message;
      e.close.hidden = state !== "error";
    }
    if (state === "done") line.timer = setTimeout(() => removeLine(line.key), 500);
    if (state === "error") line.timer = setTimeout(() => removeLine(line.key), 12000);
  }

  function removeLine(key, delay = 0) {
    const line = lines.get(key);
    if (!line) return;
    lines.delete(key);
    clearTimeout(line.timer);
    setTimeout(() => {
      conv.mutate(() => { for (const e of line.els) e.el.remove(); });
    }, delay);
  }

  // Returns the request id, or null when the backend refused. `quiet` skips
  // the progress lines (a callout shows its own for follow-ups).
  async function startAct({ action, anchorId = null, text = null, beatId = null, playId = null, quiet = false }) {
    const body = { action, anchor_utterance_id: anchorId, text: text || null };
    if (playId) body.play_id = playId;
    if (quiet) {
      try {
        const r = await transport.send("POST", "/api/brain/act", body);
        return r?.request_id || null;
      } catch (err) {
        toast(`Couldn't start: ${err.detail || err.message}`, { kind: "error", timeout: 8000 });
        return null;
      }
    }
    const home = beatId || (anchorId && store.beatOfUtterance(anchorId)?.id) || store.beats[store.beats.length - 1]?.id || null;
    localSeq += 1;
    const localKey = `local-${localSeq}`;
    const line = makeLine(localKey, home);
    setLine(line, "running", `${actionVerb(action)}…`);
    try {
      const r = await transport.send("POST", "/api/brain/act", body);
      const rid = r?.request_id;
      lines.delete(localKey);
      // No id, or brain.act_state beat the HTTP response and already drew a line.
      if (!rid || lines.has(rid)) {
        clearTimeout(line.timer);
        for (const e of line.els) e.el.remove();
        return rid || null;
      }
      line.key = rid;
      homes.set(rid, home);
      lines.set(rid, line);
      const known = store.acts.get(rid);
      if (known) renderAct(known);
      return rid;
    } catch (err) {
      const msg = err.status === 404 || err.status === 405
        ? "Tap actions need a newer Sophist backend (POST /api/brain/act is missing)."
        : `Couldn't start: ${err.detail || err.message}`;
      setLine(line, "error", msg);
      return null;
    }
  }

  function renderAct(a) {
    if (a.action === "followup") return; // the callout owns follow-up progress
    let line = lines.get(a.request_id);
    if (!line) {
      const home = homes.get(a.request_id) || store.beatOfUtterance(a.anchor_utterance_id)?.id || store.beats[store.beats.length - 1]?.id;
      line = makeLine(a.request_id, home);
    }
    if (a.state === "running") setLine(line, "running", a.message || `${actionVerb(a.action)}…`);
    else if (a.state === "done") setLine(line, "done", a.message || "Done");
    else if (a.state === "error") setLine(line, "error", a.message || "That didn't work. Try again in a moment.");
  }

  store.on("act", renderAct);
  store.on("settings", updateNote);
  store.on("reset", () => {
    selected = null;
    selText = null;
    bar.remove();
    for (const line of lines.values()) clearTimeout(line.timer);
    lines.clear();
    homes.clear();
  });

  return {
    startAct,
    run,
    clearSelection,
    hasSelection: () => !!selected,
    selectedSpeaker: () => {
      const id = selectedAnchorId();
      return id ? store.speakerName(store.uttById.get(id)) : null;
    },
  };
}
