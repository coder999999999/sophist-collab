"""Lookup quality on a recorded session (follows beat_break.py / topic_quality.py).

1. Replay the session through the real pipeline (fast lane + optional Jev
   gate), capturing every trigger the fast lane hands to the deep lane.
   Searches are NOT run (sources are stubs), so this measures what would
   be looked up, not the cards' contents.
2. A judge labels each trigger in its context:
     useful   worth a card: a specific thing a participant may not know
              that matters to what is being discussed
     obvious  a household name nobody needs looked up (Google, Mars)
     passing  a joke, aside or throwaway mention, not being discussed
     vague    not one specific thing ("MLB guy", "Atlanta team")
     wrong    misheard, or not what the speaker meant
3. Reports counts per label per variant, and writes every trigger with its
   label to lookups-<tag>.json in the run dir.

  uv run python scripts/jev_spike/lookups.py <session dir> <out run dir> [--gate on|off|both] [--reps N] [--tag T]
  uv run python scripts/jev_spike/lookups.py --judge-only <out run dir>/lookups-<tag>.json
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import sys
from pathlib import Path
from typing import Any

import httpx

from sophist.bench.replay import Combo, ComboReplay, LaneSpec, load_input
from sophist.collab.providers import build_providers
from sophist.collab.retrieval import LookupSource, Passage
from sophist.config import load_config

JUDGE = "anthropic/claude-opus-5"
LABELS = ("useful", "obvious", "passing", "vague", "wrong")
JUDGE_SYSTEM = """You review automatic lookups made by a live conversation sidekick. For each item you get the conversation lines just before and including the line that triggered it, and the search query. Label each item with exactly one of:
- useful: a specific thing (product, tool, company, person, place, event, standard, or a checkable factual claim) that a participant might not know or want checked, and that matters to what is being discussed. A card about it would help someone follow or contribute.
- obvious: a household name almost any adult already knows (e.g. Google, Amazon, PayPal, Elon Musk, Mars, the NFL); looking it up adds nothing.
- passing: a joke, aside, filler or throwaway mention that is not what the conversation is about.
- vague: not one specific, identifiable thing (e.g. "MLB guy", "Atlanta team", "that app"), or a query no search could answer.
- wrong: misheard or garbled words, or a query that does not match what the speaker meant.
Reply with JSON {"labels": ["useful"|"obvious"|"passing"|"vague"|"wrong", ...]} in the order given."""


class Null(LookupSource):
    def __init__(self, name: str) -> None:
        self.name = name

    async def query(self, text: str, k: int = 3) -> list[Passage]:
        return []


async def replay(cfg_path: str, session: str, gate: bool) -> dict[str, Any]:
    cfg = load_config(cfg_path)
    cfg.brain.cloud_transcript_consent = True
    cfg.brain.jev.enabled = gate
    inp = load_input(session)
    lines = {u.id: {"speaker": u.speaker, "text": u.text} for u in inp.utterances}
    order = [u.id for u in inp.utterances]
    async with httpx.AsyncClient(timeout=120) as client:
        providers = build_providers(cfg.brain, client=client)
        fast = LaneSpec(cfg.brain.fast.provider, cfg.brain.fast.model)
        rep = ComboReplay(
            cfg,
            Combo(fast=fast, deep=fast),
            inp,
            providers=providers,
            sources={"wikipedia": Null("wikipedia"), "web": Null("web")},
            speed=0.0,
            consent=True,
        )
        triggers: list[dict[str, Any]] = []

        def capture(t: Any) -> bool:
            triggers.append(
                {"kind": t.kind, "query": t.query, "source": t.source, "quote": t.quote, "anchor_id": t.anchor_id}
            )
            return True

        rep.pipeline.deep.submit_trigger = capture  # type: ignore[method-assign]
        res = await rep.run()
    calls = collections.Counter(e.payload["lane"] for e in res.events if e.topic == "brain.call")
    for t in triggers:
        i = order.index(t["anchor_id"]) if t["anchor_id"] in order else len(order) - 1
        t["line"] = i
        t["context"] = [f"{lines[x]['speaker']}: {lines[x]['text']}" for x in order[max(0, i - 5) : i + 1]]
    return {"gate": gate, "triggers": triggers, "text_calls": calls.get("fast", 0), "minutes": inp.duration_seconds / 60}


async def judge(provider: Any, items: list[dict[str, Any]]) -> None:
    for start in range(0, len(items), 15):
        chunk = items[start : start + 15]
        listing = "\n\n".join(
            f"Item {k + 1}. query: {t['query']} (kind {t['kind']}, quote \"{t['quote']}\")\n" + "\n".join(t["context"])
            for k, t in enumerate(chunk)
        )
        res = await provider.complete_json(
            model=JUDGE,
            system=JUDGE_SYSTEM,
            user=listing,
            schema={
                "type": "object",
                "properties": {"labels": {"type": "array", "items": {"type": "string", "enum": list(LABELS)}}},
                "required": ["labels"],
            },
            schema_name="labels",
            max_tokens=2000,
            temperature=0.0,
        )
        labels = (res.data or {}).get("labels") or []
        if len(labels) != len(chunk):
            sys.exit(f"Judge returned {len(labels)} labels for {len(chunk)} items: {res.usage.error or res.raw[:300]}")
        for t, label in zip(chunk, labels, strict=True):
            t["label"] = label


def report(runs: list[dict[str, Any]]) -> str:
    out = [
        "| variant | lookups | /hour | " + " | ".join(LABELS) + " | useful share |",
        "|---|---|---|" + "---|" * len(LABELS) + "---|",
    ]
    for r in runs:
        c = collections.Counter(t.get("label") for t in r["triggers"])
        n = len(r["triggers"])
        name = r.get("variant") or ("gate on" if r["gate"] else "gate off")
        out.append(
            f"| {name} | {n} | {n / max(1e-9, r['minutes']) * 60:.0f} | "
            + " | ".join(str(c.get(k, 0)) for k in LABELS)
            + f" | {c.get('useful', 0) / n:.0%} |"
            if n
            else f"| {name} | 0 | 0 | " + " | ".join("0" for _ in LABELS) + " | – |"
        )
    return "\n".join(out)


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("session", nargs="?")
    ap.add_argument("out", nargs="?")
    ap.add_argument("--gate", choices=("on", "off", "both"), default="both")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--tag", default="baseline")
    ap.add_argument("--judge-only")
    ap.add_argument("--config", default="config/config.yaml")
    args = ap.parse_args()
    cfg = load_config(args.config)

    if args.judge_only:
        path = Path(args.judge_only)
        runs = json.loads(path.read_text(encoding="utf-8"))
    else:
        if not (args.session and args.out):
            sys.exit("Pass <session dir> <out run dir>, or --judge-only <file>.")
        gates = {"on": [True], "off": [False], "both": [False, True]}[args.gate]
        runs = list(
            await asyncio.gather(
                *(replay(args.config, args.session, g) for g in gates for _ in range(args.reps))
            )
        )
        for r in runs:
            r["variant"] = f"{args.tag} · gate {'on' if r['gate'] else 'off'}"
        path = Path(args.out) / f"lookups-{args.tag}.json"

    async with httpx.AsyncClient(timeout=180) as client:
        provider = build_providers(cfg.brain, client=client)["openrouter"]
        for r in runs:
            await judge(provider, r["triggers"])
    path.write_text(json.dumps(runs, indent=1), encoding="utf-8")
    print(report(runs))
    for r in runs:
        print(f"\n## {r['variant']}")
        for t in r["triggers"]:
            print(f"- [{t['label']}] L{t['line']} {t['query']}")


if __name__ == "__main__":
    asyncio.run(main())
