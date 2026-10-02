// Who is in the call, for the top bar: Discord members when connected,
// else the people heard recently. No DOM.

const nameOf = (m) => m.display || m.username || "";

export function presenceFrom({ members, recent = [], max = 4 }) {
  if (Array.isArray(members) && members.length) {
    const rank = new Map();
    recent.forEach((r, i) => rank.set(r.name, i));
    const list = members.map((m) => ({ name: nameOf(m), speaking: !!m.speaking, avatar: m.avatar_url || null })).filter((p) => p.name);
    list.sort((a, b) => (b.speaking - a.speaking) || ((rank.get(b.name) ?? -1) - (rank.get(a.name) ?? -1)));
    return { people: list.slice(0, max), listening: Math.max(0, list.length - max) };
  }
  const people = [];
  for (let i = recent.length - 1; i >= 0 && people.length < max; i--) {
    if (!people.some((p) => p.name === recent[i].name)) people.push({ name: recent[i].name, speaking: false, avatar: null });
  }
  return { people, listening: null };
}

// Only one speaker is unambiguous; overlapping speech names nobody.
export function speakingName(members) {
  const on = (Array.isArray(members) ? members : []).filter((m) => m.speaking);
  return on.length === 1 ? nameOf(on[0]) || null : null;
}

// The Discord member a transcript name belongs to, or null. Names come from
// Discord when it is connected, so an exact match is the norm; case is
// forgiven for names typed in by hand.
export function memberNamed(members, name) {
  if (!name || !Array.isArray(members)) return null;
  const exact = members.find((m) => nameOf(m) === name || m.username === name);
  if (exact) return exact;
  const low = name.toLowerCase();
  return members.find((m) => nameOf(m).toLowerCase() === low || (m.username || "").toLowerCase() === low) || null;
}

// The member behind a transcript turn: "You" is whoever Discord says is
// signed in (`self_id`), everyone else goes by name.
export function memberOf(members, selfId, { name, isUser }) {
  if (!Array.isArray(members)) return null;
  if (isUser) return (selfId && members.find((m) => m.user_id === selfId)) || null;
  return memberNamed(members, name);
}
