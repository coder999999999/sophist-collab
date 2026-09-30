// "Call audio" can be one app (per-app capture) or an output device.
// Select values: "app:<exe>" for an app, "" for the default output, or a
// device index.

export const APP_PREFIX = "app:";
// Picked on first run when it's playing or open. Most calls are Discord.
export const DEFAULT_APP = "Discord.exe";

export function sameExe(a, b) {
  return (a || "").toLowerCase() === (b || "").toLowerCase();
}

export function appName(exe) {
  return /\.exe$/i.test(exe || "") && exe.length > 4 ? exe.slice(0, -4) : exe;
}

// The app to listen to, or null for a device. raw.app is undefined until
// the user picks something, null once they pick a device. A saved app is
// kept even when the app list failed or says unsupported: the backend
// then fails or falls back loudly, instead of us quietly hearing
// everything.
export function resolveApp(raw, apps) {
  if (raw?.app === undefined) {
    if (!apps?.supported) return null;
    return (apps.apps || []).some((a) => sameExe(a.exe, DEFAULT_APP)) ? DEFAULT_APP : null;
  }
  return raw.app || null;
}

export function appOptions(apps, selected) {
  if (!apps?.supported) {
    // Keep a saved choice visible (and changeable) when one-app capture is off.
    return selected ? [{ value: APP_PREFIX + selected, label: `${appName(selected)} (unavailable)` }] : [];
  }
  const opts = (apps.apps || []).map((a) => ({
    value: APP_PREFIX + a.exe,
    label: a.name + (a.active ? " · playing" : ""),
  }));
  if (selected && !(apps.apps || []).some((a) => sameExe(a.exe, selected))) {
    opts.push({ value: APP_PREFIX + selected, label: `${appName(selected)} (not running)` });
  }
  return opts;
}

export function parseCallAudio(value) {
  if (value.startsWith(APP_PREFIX)) return { app: value.slice(APP_PREFIX.length) };
  return { app: null, loopback: value === "" ? null : Number(value) };
}
