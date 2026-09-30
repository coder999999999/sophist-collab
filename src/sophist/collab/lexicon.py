"""Room lexicon: the names and terms this room uses.

Speech-to-text mishears names it has never seen ("Jab" for "Jev", "cloud"
for "Claude") and the fast lane then writes the wrong word into the topic
title. The lexicon gathers the room's own vocabulary, from the user's
glossary and from the Discord server the call is on (server name, channel
names, member names), and hands it to the fast lane so it can write the
known spelling.

Terms seen in more places rank higher: a word that names the server and
half its channels is almost certainly a name people say out loud.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

# Discord channel-name filler: words that name a kind of channel, not a
# thing anyone mishears.
_GENERIC = frozenset(
    "general chat voice text lounge off topic offtopic memes meme music media links rules welcome "
    "announcements announcement info help support bot bots commands logs log misc random intro "
    "introductions afk stage events event gaming games game clips art pics dev the and for".split()
)
_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9']*[A-Za-z0-9]")

DEFAULT_MAX_TERMS = 40


def discord_terms(snapshot: Mapping[str, Any]) -> list[str]:
    """Terms from a `discord.state` snapshot, most frequent first."""
    names: list[str] = []
    for key in ("guild_name", "channel_name"):
        v = snapshot.get(key)
        if isinstance(v, str):
            names.append(v)
    names += [c for c in snapshot.get("guild_channels") or [] if isinstance(c, str)]
    counts: Counter[str] = Counter()
    spelling: dict[str, str] = {}
    for name in names:
        for tok in _TOKEN.findall(name):
            key = tok.lower()
            if key in _GENERIC or len(key) < 3:
                continue
            counts[key] += 1
            # Prefer a capitalised spelling if any source has one.
            if key not in spelling or (tok[0].isupper() and not spelling[key][0].isupper()):
                spelling[key] = tok
    ranked = [spelling[k] for k, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    # Member names are the other thing people say; add them after server
    # words so a big member list doesn't crowd the server's own names out.
    for m in snapshot.get("members") or []:
        display = m.get("display") if isinstance(m, dict) else None
        if isinstance(display, str) and display.strip():
            ranked.append(display.strip())
    return ranked


class RoomLexicon:
    """Merged, de-duplicated term list: glossary first, then Discord."""

    def __init__(self, glossary: Sequence[str] = (), *, max_terms: int = DEFAULT_MAX_TERMS) -> None:
        self._max = max_terms
        self._sources: dict[str, list[str]] = {"glossary": [g.strip() for g in glossary if g.strip()]}

    def set_source(self, name: str, terms: Iterable[str]) -> None:
        self._sources[name] = [t.strip() for t in terms if t.strip()]

    def update_from_discord(self, snapshot: Mapping[str, Any]) -> None:
        self.set_source("discord", discord_terms(snapshot))

    def terms(self) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for source in ("glossary", *[k for k in self._sources if k != "glossary"]):
            for t in self._sources.get(source, []):
                if t.lower() in seen:
                    continue
                seen.add(t.lower())
                out.append(t)
                if len(out) >= self._max:
                    return out
        return out


def soundex(word: str) -> str:
    """American Soundex. Coarse on purpose: "Jab"/"Jev" and
    "cloud"/"Claude" share a code, which is what mishearing looks like."""
    w = re.sub(r"[^a-z]", "", word.lower())
    if not w:
        return ""
    codes = {**dict.fromkeys("bfpv", "1"), **dict.fromkeys("cgjkqsxz", "2"), **dict.fromkeys("dt", "3"),
             "l": "4", **dict.fromkeys("mn", "5"), "r": "6"}
    out = w[0].upper()
    prev = codes.get(w[0], "")
    for ch in w[1:]:
        code = codes.get(ch, "")
        if code and code != prev:
            out += code
        if ch not in "hw":
            prev = code
    return (out + "000")[:4]


def heard_terms(terms: Sequence[str], text: str) -> list[str]:
    """Lexicon terms that sound like a word in `text` (or appear in it)."""
    words = _TOKEN.findall(text)
    heard_codes = {soundex(w) for w in words}
    heard_lower = {w.lower() for w in words}
    out: list[str] = []
    for t in terms:
        parts = _TOKEN.findall(t)
        if not parts:
            continue
        if all(p.lower() in heard_lower or soundex(p) in heard_codes for p in parts):
            out.append(t)
    return out
