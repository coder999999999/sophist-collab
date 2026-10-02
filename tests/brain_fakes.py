"""Shared fakes for brain tests: a scripted provider and a fake source."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from sophist.collab.pipeline import CollabPipeline
from sophist.collab.providers import CallUsage, CompletionResult
from sophist.collab.retrieval.base import LookupSource, Passage
from sophist.config import BrainConfig, CollabConfig, Config, DeepLaneConfig, FastLaneConfig
from sophist.event_bus import EventBus

Reply = dict[str, Any] | None | Callable[[dict[str, Any]], dict[str, Any] | None]


class ScriptedProvider:
    """Returns queued replies (or a function of the call) and records
    every call. `delay` makes calls slow enough to test concurrency."""

    cloud = False

    def __init__(self, pid: str = "ollama", replies: list[Reply] | None = None, delay: float = 0.0) -> None:
        self.id = pid
        self.label = pid
        self.replies: list[Reply] = list(replies or [])
        self.default: Reply = None
        self.calls: list[dict[str, Any]] = []
        self.delay = delay
        self.in_flight = 0
        self.max_in_flight = 0

    def availability(self) -> tuple[bool, str | None]:
        return True, None

    async def list_models(self) -> list[str]:
        return ["fast-model", "deep-model"]

    async def complete_json(self, **kw: Any) -> CompletionResult:
        self.calls.append(kw)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            reply = self.replies.pop(0) if self.replies else self.default
            data = reply(kw) if callable(reply) else reply
        finally:
            self.in_flight -= 1
        usage = CallUsage(
            provider=self.id,
            model=kw["model"],
            input_tokens=100,
            output_tokens=20,
            total_ms=12.0,
            cost_usd=0.0,
            ok=data is not None,
            error=None if data is not None else "scripted failure",
        )
        return CompletionResult(data=data, raw=str(data), usage=usage)

    async def aclose(self) -> None:
        return None


class FakeSource(LookupSource):
    def __init__(self, name: str, passages: list[Passage] | None = None) -> None:
        self.name = name
        self.passages = passages if passages is not None else [
            Passage(title=f"{name} title", body=f"{name} body text", url_or_path=f"https://{name}.example/x", source=name)
        ]
        self.queries: list[str] = []

    async def query(self, text: str, k: int = 3) -> list[Passage]:
        self.queries.append(text)
        return self.passages[:k]


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_config(**collab: Any) -> Config:
    return Config(
        brain=BrainConfig(
            # No draft period: tests pin the steady-state topic rules.
            fast=FastLaneConfig(model="fast-model", topic_settle_seconds=0.0),
            deep=DeepLaneConfig(model="deep-model"),
        ),
        collab=CollabConfig(**collab),
    )


def make_pipeline(
    provider: ScriptedProvider,
    *,
    sources: dict[str, LookupSource] | None = None,
    config: Config | None = None,
    bus: EventBus | None = None,
    extra_providers: dict[str, Any] | None = None,
    clock: FakeClock | None = None,
    jev: Any = None,
) -> CollabPipeline:
    pipeline = CollabPipeline(
        config or make_config(),
        bus or EventBus(),
        providers={"ollama": provider, **(extra_providers or {})},
        sources=sources if sources is not None else {},
        jev=jev,
    )
    if clock is not None:
        pipeline.fast._clock = clock
        pipeline.fast._cooldown._clock = clock
    return pipeline


def utt(uid: str, speaker: str, text: str, *, is_user: bool = False) -> dict[str, Any]:
    return {
        "id": uid,
        "speaker_label": f"L_{speaker}",
        "display_name": speaker,
        "text": text,
        "timestamp": "2026-09-16T12:00:00+00:00",
        "source": "mic" if is_user else "loopback",
        "is_user": is_user,
    }


def fast_reply(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "topic": "Whether rollback on staging is enough",
        "mode": "meeting",
        "mode_confidence": 0.9,
        "beat_break": False,
        "catchup": [],
        "gist": [],
        "open_question": None,
        "triggers": [],
        "play": None,
    }
    base.update(over)
    return base
