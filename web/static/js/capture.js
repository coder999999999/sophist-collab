// Capture control, audio device prefs, recording consent, and the first-run
// card shown before the first line arrives.

import { $, copyText, h, storageGet, storageSet, toast } from "./dom.js";
import { headsUpMessage } from "./logic/headsup.js";
import { jevCloudLane } from "./logic/jev.js";
import { APP_PREFIX, appOptions, parseCallAudio, resolveApp, sameExe } from "./logic/apps.js";

const AUDIO_KEY = "sophist:audio";
// v2: the wording now asks that everyone is OK with it, not just aware, so
// ticks given against the old wording don't carry over.
const CONSENT_KEY = "sophist:consent:v2";

export function cloudLanes(settings) {
  if (!settings) return [];
  const out = [];
  for (const lane of ["fast", "deep"]) {
    const id = settings[lane]?.provider;
    if (!id) continue;
    const prov = (settings.providers || []).find((p) => p.id === id);
    if (prov ? prov.cloud : id !== "ollama") out.push({ lane, provider: id, label: prov?.label || id });
  }
  const gate = jevCloudLane(settings);
  if (gate) out.push(gate);
  return out;
}

// Cloud lanes grouped by provider: [{ provider, label, lanes: ["fast", "deep"] }]
export function cloudProviders(settings) {
  const out = new Map();
  for (const c of cloudLanes(settings)) {
    if (!out.has(c.provider)) out.set(c.provider, { provider: c.provider, label: c.label, lanes: [] });
    out.get(c.provider).lanes.push(c.lane);
  }
  return [...out.values()];
}

export function laneWords(lanes) {
  return lanes.length > 1 ? `${lanes.join(" and ")} lanes` : `${lanes[0]} lane`;
}

export function fillDeviceSelect(select, devices, { loopback, value }) {
  const opts = [];
  if (loopback) opts.push(h("option", { value: "" }, "Default output (what you hear)"));
  else opts.push(h("option", { value: "" }, "No microphone"));
  for (const d of devices || []) {
    if (!!d.is_loopback !== loopback) continue;
    opts.push(h("option", { value: String(d.index) }, d.name + (d.is_default ? " · default" : "")));
  }
  select.replaceChildren(...opts);
  select.value = value == null ? "" : String(value);
  if (select.value !== (value == null ? "" : String(value))) select.value = "";
}

// "Call audio": a "Just one app" group (when Windows supports it) above
// the output devices. See logic/apps.js for the values.
export function fillCallAudio(select, devices, apps, { loopback, app }) {
  fillDeviceSelect(select, devices, { loopback: true, value: loopback });
  const appOpts = appOptions(apps, app);
  if (appOpts.length) {
    const outputs = h("optgroup", { label: "Everything you hear" }, ...select.children);
    const group = h("optgroup", { label: "Just one app" },
      ...appOpts.map((o) => h("option", { value: o.value }, o.label)));
    select.replaceChildren(group, outputs);
    select.value = loopback == null ? "" : String(loopback);
  }
  if (app) {
    const match = [...select.options].find((o) => o.value.startsWith(APP_PREFIX) && sameExe(o.value.slice(APP_PREFIX.length), app));
    if (match) select.value = match.value;
  }
}

// Pick the mic most likely to be the user's: the input on the same device as
// the output they listen on (a headset), else the Windows default input, else
// the first input. Returns a device index or null when there are no inputs.
export function autoMic(devices, loopbackIndex) {
  const inputs = (devices || []).filter((d) => !d.is_loopback);
  if (!inputs.length) return null;
  const outs = (devices || []).filter((d) => d.is_loopback);
  const out = outs.find((d) => d.index === loopbackIndex) || outs.find((d) => d.is_default);
  const hw = (name) => {
    const m = /\(([^)]*)\)/.exec(name || "");
    return (m ? m[1] : "").replace(/^\d+-\s*/, "").trim().toLowerCase();
  };
  const outHw = out ? hw(out.name) : "";
  const sameHw = outHw && inputs.find((d) => hw(d.name) === outHw);
  return (sameHw || inputs.find((d) => d.is_default) || inputs[0]).index;
}

export function resolveMic(raw, devices) {
  if (raw.mic === "none") return null;
  const inputs = (devices || []).filter((d) => !d.is_loopback);
  if (typeof raw.mic === "number" && (inputs.length === 0 || inputs.some((d) => d.index === raw.mic))) return raw.mic;
  return autoMic(devices, raw.loopback);
}

// Copy the heads-up message with what's true right now: cloud lanes, and
// whether (and how long) transcripts are kept.
export async function copyHeadsUp(ctx) {
  const privacy = await ctx.transport.get("/api/privacy");
  const msg = headsUpMessage(cloudProviders(ctx.store.settings).map((c) => c.label), {
    saved: privacy?.recording_enabled !== false,
    days: privacy?.retention_days ?? null,
  });
  if (await copyText(msg)) toast("Heads-up copied. Paste it in the call chat.", { timeout: 5000 });
  else toast(`Couldn't copy. Here it is: ${msg}`, { timeout: 30000 });
}

export function initCapture(ctx) {
  const { store, transport } = ctx;
  const firstrun = $("firstrun");
  const consent = $("fr-consent");
  const frLoop = $("fr-loop");
  const frMic = $("fr-mic");
  const frStart = $("fr-start");
  const frCloud = $("fr-cloud");
  let busy = false;

  const rawPrefs = () => storageGet(AUDIO_KEY, { loopback: null, mic: null }) || { loopback: null, mic: null };
  // Effective prefs. The mic defaults ON: without it Sophist only hears the
  // other side (loopback never contains your own voice) and treats you as a
  // silent observer. "none" is an explicit opt-out.
  const prefs = () => {
    const r = rawPrefs();
    return { loopback: r.loopback, mic: resolveMic(r, store.devices), app: resolveApp(r, store.apps) };
  };
  const hasConsent = () => storageGet(CONSENT_KEY, false) === true;

  function setPrefs(next) {
    // Keep the raw app: "never chosen" (undefined) must survive a mic
    // change, so Discord still gets picked once it opens.
    storageSet(AUDIO_KEY, { ...prefs(), app: rawPrefs().app, ...next });
    store.emit("devices");
  }

  async function loadDevices() {
    const [r, apps] = await Promise.all([
      transport.get("/api/devices"),
      transport.get("/api/capture/apps").catch(() => null),
    ]);
    store.devices = r?.devices || [];
    store.apps = apps || { supported: false, reason: null, apps: [] };
    store.emit("devices");
  }

  function renderDevices() {
    const p = prefs();
    fillCallAudio(frLoop, store.devices, store.apps, { loopback: p.loopback, app: p.app });
    fillDeviceSelect(frMic, store.devices, { loopback: false, value: p.mic });
  }

  function render() {
    const live = store.isListening;
    const empty = store.utterances.length === 0;
    const showFirst = empty && !live;
    if (showFirst && firstrun.hidden) requestAnimationFrame(() => { $("scroller").scrollTop = 0; });
    firstrun.hidden = !showFirst;
    consent.checked = hasConsent();
    frStart.disabled = busy || !consent.checked;
    frStart.textContent = busy ? "Starting…" : "Start listening";
    const cloud = cloudProviders(store.settings);
    frCloud.hidden = cloud.length === 0;
    if (cloud.length) {
      frCloud.textContent = `Transcript text (never audio) goes to ${cloud.map((c) => `${c.label} (${laneWords(c.lanes)})`).join(" and ")}. Change this in Settings.`;
    }
    store.emit("ui", { busy });
  }

  async function start() {
    if (busy) return;
    if (!hasConsent()) {
      firstrun.hidden = false;
      consent.focus();
      toast("Tick the box confirming the others know first.", { timeout: 5000 });
      return;
    }
    busy = true;
    render();
    const p = prefs();
    try {
      await transport.send("POST", "/api/capture/start", { loopback_device_index: p.loopback, mic_device_index: p.mic, app: p.app });
    } catch (err) {
      toast(`Couldn't start listening: ${err.detail || err.message}`, { kind: "error", timeout: 12000 });
    } finally {
      busy = false;
      render();
    }
  }

  async function stop() {
    if (busy) return;
    busy = true;
    render();
    try {
      await transport.send("POST", "/api/capture/stop", {});
    } catch (err) {
      toast(`Couldn't stop: ${err.detail || err.message}`, { kind: "error", timeout: 10000 });
    } finally {
      busy = false;
      render();
    }
  }

  consent.addEventListener("change", () => {
    storageSet(CONSENT_KEY, consent.checked);
    render();
  });
  frLoop.addEventListener("change", () => setPrefs(parseCallAudio(frLoop.value)));
  frMic.addEventListener("change", () => setPrefs({ mic: frMic.value === "" ? "none" : Number(frMic.value) }));
  frStart.addEventListener("click", start);
  $("fr-headsup").addEventListener("click", () => copyHeadsUp(ctx));

  store.on("devices", renderDevices);
  for (const t of ["reset", "utterance", "capture", "settings"]) store.on(t, render);
  render();

  return {
    start, stop, loadDevices, prefs, setPrefs,
    toggle: () => (store.isListening ? stop() : start()),
    isBusy: () => busy,
  };
}
