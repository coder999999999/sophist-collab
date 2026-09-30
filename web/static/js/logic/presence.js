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
