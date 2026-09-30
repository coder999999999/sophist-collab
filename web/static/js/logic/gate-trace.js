// Jev gate trace (WP11 debug): turns `brain.gate` payloads into what the
// dev console's Gate tab shows. Pure, so web/tests/gate-trace.test.js can
// cover it.

// { calls, text, skipped, fallback, skipRate, p50 } over the given traces.
export function gateStats(rows) {
  const out = { calls: rows.length, text: 0, skipped: 0, fallback: 0, skipRate: 0, p50: null };
  const ms = [];
  for (const r of rows) {
    if (r.outcome === "skipped") out.skipped += 1;
    else if (r.outcome === "fallback") out.fallback += 1;
    else out.text += 1;
    if (r.ok && typeof r.total_ms === "number") ms.push(r.total_ms);
  }
  if (rows.length) out.skipRate = out.skipped / rows.length;
  if (ms.length) {
    ms.sort((a, b) => a - b);
    out.p50 = ms[Math.floor((ms.length - 1) / 2)];
  }
  return out;
}

const OUTCOME_LABEL = { skipped: "skipped", text: "text call", fallback: "Jev failed · full round" };

// The one-line summary: outcome, why, and the headline scores.
export function gateHeadline(row) {
  const bits = [];
  if (row.mode) bits.push(`mode ${row.mode.choice} ${pct(row.mode.confidence)}`);
  if (row.beat_break) bits.push(`beat ${fmt(row.beat_break.score)}/${fmt(row.beat_break.threshold)}`);
  const lookups = row.picked?.lookups?.length || 0;
  if (lookups) bits.push(`${lookups} lookup${lookups === 1 ? "" : "s"}${row.picked.source ? ` → ${row.picked.source}` : ""}`);
  if (row.picked?.play) bits.push(`play ${row.picked.play.kind} @${row.picked.play.line_id}`);
  return {
    outcome: row.outcome || "text",
    label: OUTCOME_LABEL[row.outcome] || row.outcome,
    wrote: row.wrote || [],
    bits,
    error: row.ok === false ? row.error || "no answer" : null,
  };
}

// Why the topic did or didn't change, in words.
export function beatReason(bb) {
  if (!bb) return "";
  if (bb.first_topic) return "first topic of the session";
  const over = bb.score > bb.threshold;
  if (over && !bb.gap_ok) return "over threshold, but too soon after the last topic change";
  if (over) return "over threshold: topic rewritten";
  return "under threshold: topic unchanged";
}

// Score rows for the detail view, strongest first within each group.
// Each: { group, label, line_id, score, threshold, passed, note }.
export function gateScores(row) {
  const out = [];
  const lt = row.lookup_threshold;
  for (const t of row.terms || []) {
    out.push({ group: "term", label: t.term, line_id: t.line_id, score: t.score, threshold: lt, passed: t.passed, note: "" });
  }
  for (const c of row.claims || []) {
    out.push({ group: "claim", label: "factual claim", line_id: c.line_id, score: c.score, threshold: lt, passed: c.passed, note: "" });
  }
  for (const p of row.plays || []) {
    out.push({
      group: "play",
      label: p.kind,
      line_id: p.line_id,
      score: p.score,
      threshold: row.play_threshold,
      passed: p.passed,
      note: p.allowed ? "" : "kind not allowed in this mode",
    });
  }
  const order = { term: 0, claim: 1, play: 2 };
  return out.sort((a, b) => order[a.group] - order[b.group] || b.score - a.score);
}

function fmt(n) {
  return typeof n === "number" ? n.toFixed(2) : "–";
}

function pct(n) {
  return typeof n === "number" ? `${Math.round(n * 100)}%` : "";
}
