// "Show costs and speed": off by default. When off, the topbar meter and the
// model · latency · $ bits under each callout are hidden by CSS
// (:root:not([data-costs="on"])). index.html applies the saved value before
// first paint so the meter never flashes; this module owns changes after that.

export const COSTS_KEY = "sophist:showCosts";

export function applyCosts(on, root = globalThis.document?.documentElement) {
  if (!root) return;
  if (on) root.dataset.costs = "on";
  else delete root.dataset.costs;
}

// Split a play's footer into what everyone sees and the stats the switch hides.
export function metaParts(play, source, fmt) {
  const base = [];
  if (play.origin === "tap") base.push("you asked");
  if (source) base.push(source);
  const stats = [];
  if (play.model) stats.push(fmt.model(play.model));
  if (play.latency_ms != null) stats.push(fmt.ms(play.latency_ms));
  if (play.cost_usd) stats.push(fmt.usd(play.cost_usd));
  return { base: base.join(" · "), stats: stats.join(" · ") };
}
