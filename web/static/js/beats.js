// Conversation spine: beats (one speaker turn), live partials, separators.
// One writer: every DOM change goes through apply(), which keeps the line
// the reader is looking at still, batches live updates per frame, and lets
// the column-reverse scroller hold the live end without JS pinning.

import { $, h, fmtClock, tsMs, storageGet } from "./dom.js";
import { createTalkHold, memberOf } from "./logic/presence.js";
import { isBackchannel, partialPlacement, LIVE_STRIP_KEY, SETTLE_AFTER } from "./logic/transcript.js";
import { advance, createTyper, retarget, shownText, wordDelay } from "./logic/typing.js";

const END_SLOP = 80;
const REVERSED = true; // column-reverse scroller (docs/superpowers/plans/2026-09-29-hangout-view.md, Task 10.1)

export function initConversation(ctx) {
  const { store, transport } = ctx;
  const scroller = $("scroller");
  const spine = $("spine");
  const parts = new Map();
  const dividers = new Map();
  const partials = new Map(); // stream → { beatId, gap, span, textEl, pendingEl, strip, job, lastAt }
  const strips = new Map(); // stream → { el, nameEl, textEl, linger }: the live strip, kept between lines
  const STRIP_LINGER_MS = 1500; // an empty strip waits this long for the next line before it goes
  const beatEls = [];
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const DEFAULT_TICK_MS = 600; // until we've seen how often partials arrive
  const SETTLE_BUDGET_MS = 300; // fast-type a final's remaining words in about this
  const SETTLE_MAX_MS = 500; // beyond this the final just lands
  const settling = new Set(); // typing jobs revealing a final into its span
  const bottomListeners = [];
  let atEnd = true;
  let queue = [];
  let raf = 0;
  let intentUntil = 0;

  const intent = (ms) => () => { intentUntil = Math.max(intentUntil, performance.now() + ms); };
  scroller.addEventListener("wheel", intent(500), { passive: true });
  scroller.addEventListener("touchmove", intent(1500), { passive: true });
  scroller.addEventListener("touchend", intent(1500), { passive: true });
  scroller.addEventListener("keydown", intent(800));
  scroller.addEventListener("pointerdown", () => { intentUntil = Infinity; });
  window.addEventListener("pointerup", () => { if (intentUntil === Infinity) intentUntil = performance.now() + 500; });

  const distanceFromEnd = () => (REVERSED
    ? Math.abs(scroller.scrollTop)
    : scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight);
  const pinEnd = () => { scroller.scrollTop = REVERSED ? 0 : scroller.scrollHeight; };

  function setAtEnd(value) {
    if (value === atEnd) return;
    atEnd = value;
    for (const fn of bottomListeners) fn(atEnd);
  }

  function syncAtEnd() {
    const gap = distanceFromEnd();
    if (gap < END_SLOP) setAtEnd(true);
    else if (performance.now() < intentUntil || gap > scroller.clientHeight) setAtEnd(false);
  }

  scroller.addEventListener("scroll", syncAtEnd, { passive: true });

  // ── The one writer ──────────────────────────────────────────────────────

  // The first transcript row whose bottom is below the scroller's top edge,
  // found by geometry (binary search over the spine's rows) so overlays such
  // as the catch-up card can't hide it.
  function anchorEl() {
    const top = scroller.getBoundingClientRect().top + 1;
    const rows = spine.children;
    let lo = 0;
    let hi = rows.length - 1;
    let found = null;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (rows[mid].getBoundingClientRect().bottom > top) { found = rows[mid]; hi = mid - 1; } else lo = mid + 1;
    }
    return found;
  }

  function apply(fns) {
    // A write can run before the scroll event for the reader's last move
    // (or with none at all in a hidden tab); read the position directly.
    syncAtEnd();
    const hold = atEnd ? null : anchorEl();
    const before = hold ? hold.getBoundingClientRect().top : 0;
    for (const fn of fns) {
      try { fn(); } catch (e) { console.error("[beats] update failed", e); }
    }
    if (hold && hold.isConnected) {
      const delta = hold.getBoundingClientRect().top - before;
      if (Math.abs(delta) > 0.5) scroller.scrollTop += delta;
    } else if (atEnd) {
      pinEnd();
    }
  }

  function flush() {
    raf = 0;
    const fns = queue;
    queue = [];
    apply(fns);
  }

  function schedule(fn) {
    queue.push(fn);
    if (!raf) raf = requestAnimationFrame(flush);
  }

  function mutate(fn) {
    apply([fn]);
  }

  // ── Builders ────────────────────────────────────────────────────────────

  function uttSpan(u) {
    return h("span", { class: "utt", dataset: { uid: u.id }, title: fmtClock(u.timestamp, true), text: u.text });
  }

  function uttEl(p, id) {
    return p.text.querySelector(`.utt[data-uid="${CSS.escape(id)}"]`);
  }

  function appendUtt(p, u) {
    if (!u || uttEl(p, u.id)) return;
    if (p.text.childNodes.length) p.text.append(" ");
    p.text.append(uttSpan(u));
  }

  function markBackchannel(beat, p) {
    const only = beat.uttIds.length === 1 ? store.uttById.get(beat.uttIds[0]) : null;
    p.el.classList.toggle("bc", !!only && isBackchannel(only.text));
  }

  // `onlyId`: render just that utterance. Live handlers are deferred a frame,
  // and the store may already hold later utterances of the same beat (one
  // chunk can yield several); each of those has its own handler queued, so
  // rendering them here too would show them twice.
  function buildBeat(beat, onlyId = null) {
    const first = store.uttById.get(beat.uttIds[0]);
    const name = store.speakerName(first);
    const el = h("article", { class: beat.isUser ? "beat user" : "beat", dataset: { beatId: beat.id, spk: beat.speaker } });
    el.style.setProperty("--spk", store.speakerColor(beat.label, beat.isUser));
    const nameEl = h("span", { class: "name", text: name });
    const av = avatarSlot(beat.isUser ? null : name, beat.isUser);
    const time = h("time", { class: "beat-time", datetime: first?.timestamp || "", text: fmtClock(first?.timestamp) });
    const prizes = h("span", { class: "prizes" }); // live prize icons (prizes.js)
    const who = h("div", { class: "beat-who", "aria-hidden": "true" },
      h("span", { class: "name-row" }, av, nameEl),
      h("span", { class: "beat-meta" }, prizes, time, h("span", { class: "beat-status", text: "talking" })));
    const sr = h("span", { class: "sr-only", text: `${name}: ` });
    const text = h("p", { class: "beat-text", tabindex: "0", "aria-describedby": "beat-hint" });
    const plays = h("div", { class: "beat-plays" });
    const work = h("div", { class: "beat-work" });
    el.append(who, h("div", { class: "beat-body" }, sr, text, plays, work));
    const p = { el, head: who, name: nameEl, av, prizes, sr, time, text, plays, work };
    parts.set(beat.id, p);
    for (const id of beat.uttIds) {
      if (onlyId && id !== onlyId) continue;
      appendUtt(p, store.uttById.get(id));
    }
    markBackchannel(beat, p);
    return p;
  }

  function trackBeat(el) {
    beatEls.push(el);
    if (beatEls.length > SETTLE_AFTER) beatEls[beatEls.length - 1 - SETTLE_AFTER].classList.add("settled");
  }

  function buildSep(text, extra = {}) {
    return h("div", { class: "sep", role: "separator", ...extra }, h("span", { class: "sep-text", text }));
  }

  function buildDivider(t) {
    return buildSep(`${t.topic} · ${fmtClock(t.ts)}`, { "aria-label": `New topic: ${t.topic}`, dataset: { anchor: t.anchor_utterance_id } });
  }

  function buildJoined(j) {
    return buildSep(`You joined at ${fmtClock(j.ts)}`, { dataset: { joined: "1" } });
  }

  // New finished content goes above any pending live turns.
  function appendToSpine(node) {
    const pending = spine.querySelector(":scope > .pending");
    spine.insertBefore(node, pending);
  }

  function refreshHead(beatId) {
    const p = parts.get(beatId);
    const beat = store.beatById.get(beatId);
    if (!p || !beat) return;
    const prev = p.el.previousElementSibling;
    p.el.classList.toggle("cont", !!prev && prev.classList.contains("beat") && !prev.classList.contains("pending") && prev.dataset.spk === beat.speaker);
  }

  // ── Typing ──────────────────────────────────────────────────────────────
  // A job reveals a typer's queued words into one element, one word per
  // timer tick, spending about `budget` ms on the queue. Writes go through
  // schedule() like every other DOM change.

  function stopTyping(job) {
    if (!job?.timer) return;
    clearTimeout(job.timer);
    job.timer = 0;
  }

  // Live text is one span per word, so a new word can fade in (CSS .w)
  // while the words already on screen stay put; a revision rewrites only
  // the words that changed.
  function paintWords(el, typer) {
    const words = typer.target.slice(0, typer.shown);
    if (!el.childElementCount && el.firstChild) el.textContent = "";
    while (el.childElementCount > words.length) el.lastElementChild.remove();
    words.forEach((word, i) => {
      const text = i ? ` ${word}` : word;
      const kid = el.children[i];
      if (!kid) el.append(h("span", { class: "w", text }));
      else if (kid.textContent !== text) kid.textContent = text;
    });
  }

  function paint(job) {
    if (job.words) paintWords(job.el, job.typer);
    else job.el.textContent = shownText(job.typer);
  }

  function keepTyping(job) {
    stopTyping(job);
    const { typer } = job;
    if (reduceMotion.matches) {
      while (advance(typer)) { /* all at once */ }
      paint(job);
      job.onDone?.();
      return;
    }
    // Each partial shows its first new word at once, then paces the rest.
    const step = () => {
      job.timer = 0;
      if (!advance(typer)) { job.onDone?.(); return; }
      schedule(() => paint(job));
      const left = typer.target.length - typer.shown;
      if (left > 0) job.timer = setTimeout(step, wordDelay(left, job.budget));
      else job.onDone?.();
    };
    // A revision may have taken words back: show that now, not at the next word.
    schedule(() => paint(job));
    step();
  }

  // The final utterance lands where its partial was typing: keep the words
  // already on screen and quickly type the rest, so the swap doesn't blink.
  function settle(rec, span, text) {
    if (!rec || !span) return;
    stopTyping(rec.job);
    const typer = retarget(rec.job.typer, text, true);
    if (typer.shown === 0) return;
    const left = typer.target.length - typer.shown;
    if (left * wordDelay(left, SETTLE_BUDGET_MS) > SETTLE_MAX_MS) return;
    span.textContent = shownText(typer);
    const job = { typer, el: span, budget: SETTLE_BUDGET_MS, timer: 0, onDone: () => settling.delete(job) };
    settling.add(job);
    keepTyping(job);
  }

  // ── Partials ────────────────────────────────────────────────────────────

  function dropPartial(rec) {
    if (!rec) return;
    stopTyping(rec.job);
    if (rec.strip) {
      emptyStrip(rec.strip);
      return;
    }
    if (rec.pendingEl) {
      rec.pendingEl.remove();
      return;
    }
    rec.gap?.remove();
    rec.span.remove();
    parts.get(rec.beatId)?.el.classList.remove("talking");
  }

  function takePartial(stream) {
    const rec = partials.get(stream) || null;
    partials.delete(stream);
    return rec;
  }

  // ── Live strip ──────────────────────────────────────────────────────────
  // One row per stream under the last turn. Words type in there and never
  // inside someone's turn; when the attributed final lands, the strip
  // empties and the line fades in above it. Between lines the empty strip
  // lingers briefly so back-to-back speech doesn't make it blink.

  function openStrip(stream, isUser) {
    let s = strips.get(stream);
    if (s) {
      clearTimeout(s.linger);
      s.linger = 0;
      s.el.classList.remove("idle");
      return s;
    }
    const nameEl = h("span", { class: "name" });
    const av = avatarSlot(null);
    const textEl = h("span", { class: "partial-text" });
    const el = h("article", { class: isUser ? "beat pending talking live-strip user" : "beat pending talking live-strip", "aria-hidden": "true" },
      h("div", { class: "beat-who" }, h("span", { class: "name-row" }, av, nameEl), h("span", { class: "beat-status", text: "live" })),
      h("div", { class: "beat-body" }, h("p", { class: "beat-text" }, h("span", { class: "partial" }, textEl, h("span", { class: "caret" })))));
    spine.append(el);
    s = { el, nameEl, av, textEl, linger: 0 };
    strips.set(stream, s);
    return s;
  }

  // Who Discord says is talking right now, as a hint only: it follows the
  // speaking flag live and is never written into the transcript.
  function nameStrip(s, isUser, speaking) {
    s.nameEl.textContent = isUser ? "You" : speaking || "";
    s.av.dataset.name = isUser ? "" : speaking || "";
    s.av.dataset.user = isUser ? "1" : "";
    paintAvatars();
  }

  function emptyStrip(s) {
    s.textEl.replaceChildren();
    s.el.classList.add("idle");
    clearTimeout(s.linger);
    s.linger = setTimeout(() => schedule(() => {
      if (!s.el.classList.contains("idle")) return;
      s.el.remove();
      for (const [stream, v] of strips) if (v === s) strips.delete(stream);
    }), STRIP_LINGER_MS);
  }

  function clearStrips() {
    for (const s of strips.values()) clearTimeout(s.linger);
    strips.clear();
  }

  function showPartial(d) {
    const stream = d.stream || "loopback";
    const text = String(d.text || "").trim();
    schedule(() => {
      const rec = partials.get(stream);
      if (!text) {
        dropPartial(takePartial(stream));
        return;
      }
      const now = performance.now();
      if (rec) {
        // Pace the reveal to how often this stream's partials arrive.
        const dt = now - rec.lastAt;
        rec.lastAt = now;
        if (dt > 0) rec.job.budget = Math.min(1500, Math.max(250, (rec.job.budget + dt) / 2));
        if (rec.strip) nameStrip(rec.strip, d.is_user, ctx.speakingName?.() || null);
        retarget(rec.job.typer, text);
        keepTyping(rec.job);
        return;
      }
      const job = { typer: retarget(createTyper(), text), el: null, words: true, budget: DEFAULT_TICK_MS, timer: 0 };
      const lastBeat = store.beats[store.beats.length - 1] || null;
      const lastUtt = lastBeat ? store.uttById.get(lastBeat.uttIds[lastBeat.uttIds.length - 1]) : null;
      const speaking = ctx.speakingName?.() || null;
      const where = partialPlacement({
        stream,
        isUser: !!d.is_user,
        speaking: d.is_user ? null : speaking,
        roster: !!ctx.rosterKnown?.(),
        strip: storageGet(LIVE_STRIP_KEY, true) !== false,
        now: transport.now(),
        last: lastBeat && parts.has(lastBeat.id) ? {
          source: lastBeat.source,
          isUser: lastBeat.isUser,
          closed: lastBeat.sealed || store.joinedAfter?.uttId === lastUtt?.id,
          lastTs: tsMs(lastUtt?.timestamp),
          name: store.speakerName(lastUtt),
        } : null,
      });
      if (where === "strip") {
        const s = openStrip(stream, !!d.is_user);
        nameStrip(s, d.is_user, speaking);
        job.el = s.textEl;
        partials.set(stream, { beatId: null, gap: null, span: null, textEl: s.textEl, pendingEl: null, strip: s, job, lastAt: now });
        keepTyping(job);
        return;
      }
      const textEl = h("span", { class: "partial-text" });
      job.el = textEl;
      const span = h("span", { class: "partial", "aria-hidden": "true" }, textEl, h("span", { class: "caret" }));
      if (where === "append") {
        const p = parts.get(lastBeat.id);
        const gap = document.createTextNode(" ");
        p.text.append(gap, span);
        p.el.classList.add("talking");
        partials.set(stream, { beatId: lastBeat.id, gap, span, textEl, pendingEl: null, job, lastAt: now });
      } else {
        const name = d.is_user ? "You" : speaking || "…";
        const el = h("article", { class: d.is_user ? "beat pending talking user" : "beat pending talking", "aria-hidden": "true" },
          h("div", { class: "beat-who" },
            h("span", { class: "name-row" }, avatarSlot(d.is_user ? null : speaking, !!d.is_user), h("span", { class: "name", text: name })),
            h("span", { class: "beat-status", text: "talking" })),
          h("div", { class: "beat-body" }, h("p", { class: "beat-text" }, span)));
        spine.append(el);
        paintAvatars();
        partials.set(stream, { beatId: null, gap: null, span, textEl, pendingEl: el, job, lastAt: now });
      }
      keepTyping(job);
    });
  }

  // ── Discord avatars ─────────────────────────────────────────────────────
  // With Discord connected, each turn shows its speaker's Discord picture
  // by the name. "You" turns get the signed-in user's picture. The slot
  // stays empty when no Discord member is behind the name (a voice-matched
  // "Speaker 2").
  //
  // While someone talks, a ring lights where their words are landing, like
  // Discord's voice list: their live line, or the last turn when it is
  // theirs and nothing live is showing. A turn further up never lights (the
  // top bar says who is talking), so the ring doesn't jump up and back down.

  const TALK_HOLD_MS = 800;
  const talkHold = createTalkHold(TALK_HOLD_MS);
  let holdTimer = 0;

  function discordState() {
    const d = ctx.discord?.state();
    return d?.connected ? d : null;
  }

  function avatarSlot(name, isUser = false) {
    return h("span", { class: "beat-av", hidden: true, dataset: { name: name || "", user: isUser ? "1" : "" } });
  }

  function slotMember(d, slot) {
    return memberOf(d?.members, d?.self_id, { name: slot.dataset.name, isUser: !!slot.dataset.user });
  }

  function setAvatar(slot, member) {
    const key = member ? `${member.user_id}|${member.avatar_url || ""}|${slot.dataset.name}` : "";
    if (slot.dataset.key === key) return;
    slot.dataset.key = key;
    slot.hidden = !member;
    slot.classList.remove("speaking");
    // The letter stays underneath: a broken or slow image shows it.
    slot.textContent = member ? ((slot.dataset.name || member.display || member.username || "")[0] || "?").toUpperCase() : "";
    if (member?.avatar_url) {
      const img = h("img", { src: member.avatar_url, alt: "", loading: "lazy", referrerpolicy: "no-referrer" });
      img.addEventListener("error", () => img.remove());
      slot.append(img);
    }
  }

  function paintAvatars() {
    const d = discordState();
    const { talking, next } = talkHold.update(d?.members, performance.now());
    clearTimeout(holdTimer);
    if (next != null) holdTimer = setTimeout(() => schedule(paintAvatars), next - performance.now() + 20);
    const lit = new Set();
    const live = spine.querySelectorAll(".pending .beat-av");
    for (const slot of live) {
      const m = slotMember(d, slot);
      setAvatar(slot, m);
      const on = !!m && talking.has(m.user_id) && !lit.has(m.user_id);
      slot.classList.toggle("speaking", on);
      if (on) lit.add(m.user_id);
    }
    // The last run of turns: a turn that continues the one above hides its
    // head, so the ring goes on the run's first turn.
    let head = null;
    for (let i = store.beats.length - 1; i >= 0; i--) {
      const p = parts.get(store.beats[i].id);
      if (!p) continue;
      head = p;
      if (!p.el.classList.contains("cont")) break;
    }
    for (const beat of store.beats) {
      const p = parts.get(beat.id);
      if (!p) continue;
      p.av.dataset.name = beat.isUser ? "" : store.speakerName(store.uttById.get(beat.uttIds[0]));
      const m = slotMember(d, p.av);
      setAvatar(p.av, m);
      p.av.classList.toggle("speaking", p === head && !live.length && !!m && talking.has(m.user_id));
    }
  }

  // ── Full render (reset / reconnect) ─────────────────────────────────────

  function renderAll() {
    if (raf) cancelAnimationFrame(raf);
    raf = 0;
    queue = [];
    parts.clear();
    dividers.clear();
    for (const rec of partials.values()) stopTyping(rec.job);
    partials.clear();
    clearStrips();
    for (const job of settling) stopTyping(job);
    settling.clear();
    beatEls.length = 0;
    const frag = document.createDocumentFragment();
    let prevKey = null;
    const joined = store.joinedAfter;
    for (const beat of store.beats) {
      const p = buildBeat(beat);
      const brk = store.breaks.get(beat.uttIds[0]);
      if (brk) {
        const d = buildDivider(brk);
        dividers.set(beat.uttIds[0], d);
        frag.append(d);
        prevKey = null;
      }
      p.el.classList.toggle("cont", prevKey === beat.speaker);
      prevKey = beat.speaker;
      frag.append(p.el);
      beatEls.push(p.el);
      if (joined && beat.uttIds.includes(joined.uttId)) {
        frag.append(buildJoined(joined));
        prevKey = null;
      }
    }
    for (const el of beatEls.slice(0, -SETTLE_AFTER)) el.classList.add("settled");
    spine.replaceChildren(frag);
    paintAvatars();
    setAtEnd(true);
    pinEnd();
  }

  store.on("reset", renderAll);

  // ── Live events ─────────────────────────────────────────────────────────

  store.on("utterance", ({ utt, beat, isNewBeat }) => schedule(() => {
    let rec = takePartial(utt.source || "loopback");
    // From the strip, the final fades in whole under its real speaker.
    const arrive = !!rec?.strip;
    if (arrive) {
      dropPartial(rec);
      rec = null;
    }
    if (isNewBeat) {
      dropPartial(rec);
      const p = buildBeat(beat, utt.id);
      if (arrive) p.el.classList.add("arrive");
      if (store.breaks.has(utt.id)) {
        const d = buildDivider(store.breaks.get(utt.id));
        dividers.set(utt.id, d);
        appendToSpine(d);
      }
      appendToSpine(p.el);
      trackBeat(p.el);
      refreshHead(beat.id);
      settle(rec, uttEl(p, utt.id), utt.text);
      return;
    }
    const p = parts.get(beat.id);
    if (!p) return;
    if (rec && rec.beatId === beat.id && !uttEl(p, utt.id)) {
      const span = uttSpan(utt);
      rec.span.replaceWith(span);
      p.el.classList.remove("talking");
      settle(rec, span, utt.text);
    } else {
      dropPartial(rec);
      appendUtt(p, utt);
      if (arrive) uttEl(p, utt.id)?.classList.add("arrive");
      settle(rec, p.text.lastElementChild, utt.text);
    }
    markBackchannel(beat, p);
  }));

  store.on("split", ({ from, to }) => schedule(() => {
    const src = parts.get(from.id);
    if (!src) return;
    const moved = new Set(to.uttIds);
    for (const span of [...src.text.querySelectorAll(".utt")]) {
      if (!moved.has(span.dataset.uid)) continue;
      const prev = span.previousSibling;
      if (prev && prev.nodeType === Node.TEXT_NODE) prev.remove();
      span.remove();
    }
    const p = buildBeat(to);
    src.el.after(p.el);
    trackBeat(p.el);
    markBackchannel(from, src);
    refreshHead(to.id);
  }));

  store.on("topic", (t) => {
    if (!t.beat_break || !t.anchor_utterance_id) return;
    schedule(() => {
      const anchorId = t.anchor_utterance_id;
      if (dividers.has(anchorId)) return;
      const brk = store.breaks.get(anchorId);
      const beat = store.beatOfUtterance(anchorId);
      const p = beat && parts.get(beat.id);
      if (!brk || !p) return;
      const d = buildDivider(brk);
      spine.insertBefore(d, p.el);
      dividers.set(anchorId, d);
      refreshHead(beat.id);
    });
  });

  store.on("speaker", () => schedule(() => {
    for (const [beatId, p] of parts) {
      const beat = store.beatById.get(beatId);
      if (!beat) continue;
      const name = store.speakerName(store.uttById.get(beat.uttIds[0]));
      p.name.textContent = name;
      p.sr.textContent = `${name}: `;
      p.el.dataset.spk = beat.speaker;
      p.el.style.setProperty("--spk", store.speakerColor(beat.label, beat.isUser));
    }
    for (const beatId of parts.keys()) refreshHead(beatId);
  }));

  // Registered after the handlers above, so new turns exist by the time it runs.
  for (const ev of ["presence", "utterance", "speaker"]) store.on(ev, () => schedule(paintAvatars));

  store.on("capture", () => {
    if (store.isListening) return;
    schedule(() => {
      for (const rec of partials.values()) dropPartial(rec);
      partials.clear();
    });
  });

  return {
    getParts: (beatId) => parts.get(beatId),
    isAtBottom: () => atEnd,
    shouldStick: () => atEnd && !ctx.actions?.hasSelection(),
    onBottomChange: (fn) => bottomListeners.push(fn),
    schedule,
    mutate,
    keepBottom: mutate,
    scrollToBottom() { if (atEnd) pinEnd(); },
    jumpToLive() {
      scroller.scrollTo({ top: REVERSED ? 0 : scroller.scrollHeight, behavior: "smooth" });
      // Smooth scrolling needs frames; finish the job if it didn't land.
      setTimeout(() => {
        if (distanceFromEnd() >= END_SLOP) pinEnd();
        syncAtEnd();
      }, 600);
    },
    flash(el) {
      if (!el) return;
      intentUntil = performance.now() + 1500;
      el.scrollIntoView({ block: "center", behavior: "smooth" });
      el.classList.remove("flash");
      void el.offsetWidth;
      el.classList.add("flash");
    },
    partial: showPartial,
    appendNote(el) { schedule(() => appendToSpine(el)); },
  };
}
