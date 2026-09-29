// Appearance: follow the OS, or force light/dark. index.html applies the
// saved value before first paint; this module owns changes after that.

export const THEME_KEY = "sophist:theme";

export function normalizeTheme(v) {
  return v === "light" || v === "dark" ? v : "system";
}

export function applyTheme(v, root = globalThis.document?.documentElement) {
  if (!root) return;
  const t = normalizeTheme(v);
  if (t === "system") delete root.dataset.theme;
  else root.dataset.theme = t;
}
