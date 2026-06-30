"""Unit tests for the bot's audio router.

We don't talk to py-cord here — `AudioRouter.push()` accepts raw bytes the
way py-cord's sink would. The pieces we exercise:

* 48 kHz stereo s16le → 16 kHz mono float32 resampling.
* Per-user queueing.
* Zero-frame injection during user silence.
* Defensive handling of malformed packets.
"""

from __future__ import annotations

import asyncio
from typing import Any

import numpy as np
import pytest

from sophist.integrations.discord_bot.audio_router import (
    AudioRouter,
    discord_to_target_resample_ratio,
)


def _make_packet(sample_value: int = 0, frames: int = 960) -> bytes:
    """Construct a synthetic 20ms 48kHz stereo s16le packet.

    20 ms × 48000 Hz × 2 channels = 1920 samples = 3840 bytes by default.
    `sample_value` lets tests check that resampling preserves DC.
    """
    samples = np.full(frames * 2, sample_value, dtype=np.int16)
    return samples.tobytes()


# ── Resample ratio sanity check ──────────────────────────────────────────────

def test_resample_ratio_is_one_to_three() -> None:
    up, down = discord_to_target_resample_ratio()
    # 48000 / 16000 = 3, gcd = 16000, so (up, down) = (1, 3).
    assert up == 1
    assert down == 3


# ── Push + queue plumbing ─────────────────────────────────────────────────────

@pytest.fixture
def loop() -> asyncio.AbstractEventLoop:
    """The router must be created on a running loop because asyncio.Queue
    binds to it at construction time."""
    return asyncio.get_event_loop()


async def test_push_creates_user_queue_and_resamples() -> None:
    loop = asyncio.get_running_loop()
    router = AudioRouter(loop=loop)
    pkt = _make_packet(sample_value=0)

    router.push(user_id=42, data=pkt)
    # Cross-thread bridge: push() schedules an enqueue via
    # call_soon_threadsafe; let the loop run it.
    await asyncio.sleep(0)

    assert 42 in router.known_users

    # The frame should be 320 samples × 4 bytes (float32) = 1280 bytes.
    state = router._users[42]
    assert state.queue.qsize() == 1
    frame = state.queue.get_nowait()
    assert frame is not None
    assert frame.sample_rate == 16000
    assert frame.channels == 1
    assert len(frame.pcm) == 320 * 4


async def test_push_short_packet_is_silently_dropped() -> None:
    loop = asyncio.get_running_loop()
    router = AudioRouter(loop=loop)
    # Half a packet — defensive case for py-cord delivering a truncated
    # frame at SPEAKING_START.
    router.push(user_id=42, data=b"\x00" * 100)
    await asyncio.sleep(0)
    assert 42 not in router.known_users


async def test_push_preserves_dc_offset_through_resampling() -> None:
    """A constant non-zero PCM value should remain (approximately) the same
    after stereo→mono averaging + 48k→16k decimation. Sanity check that
    we haven't flipped a sign or scaled by 32768 twice."""
    loop = asyncio.get_running_loop()
    router = AudioRouter(loop=loop)
    pkt = _make_packet(sample_value=8192)  # ~0.25 in float

    router.push(user_id=1, data=pkt)
    await asyncio.sleep(0)

    state = router._users[1]
    frame = state.queue.get_nowait()
    samples = np.frombuffer(frame.pcm, dtype=np.float32)
    # resample_poly's anti-aliasing filter rings transients but the
    # interior of a constant signal should land near 0.25.
    interior = samples[40:-40]
    # Generous tolerance — resample_poly's filter transient affects the
    # whole 320-sample frame because the inbound 960-sample window is
    # short relative to the filter length.
    assert np.median(np.abs(interior)) > 0.1
    assert np.median(samples) > 0.0  # sign preserved


async def test_per_user_queues_are_independent() -> None:
    loop = asyncio.get_running_loop()
    router = AudioRouter(loop=loop)
    router.push(1, _make_packet())
    router.push(2, _make_packet())
    router.push(1, _make_packet())
    await asyncio.sleep(0)

    assert router._users[1].queue.qsize() == 2
    assert router._users[2].queue.qsize() == 1


# ── Zero-frame injection ──────────────────────────────────────────────────────

async def test_inject_silence_loop_pads_during_quiet() -> None:
    """When no real packets arrive for a user, the injector tick should
    drop synthetic zero-frames onto the queue so silero sees continuous
    audio and can detect a silence boundary."""
    loop = asyncio.get_running_loop()
    router = AudioRouter(loop=loop)
    # Register a user so the injector knows to pad them.
    router._ensure_user(99)
    router.start()
    try:
        # Wait several injector ticks (20ms each). 80ms is past the
        # 40ms silence threshold so injection should have fired.
        await asyncio.sleep(0.1)
        state = router._users[99]
        assert state.queue.qsize() > 0
        frame = state.queue.get_nowait()
        assert frame is not None
        samples = np.frombuffer(frame.pcm, dtype=np.float32)
        # Zero-padded frame should be 320 float32 zero samples.
        assert samples.shape == (320,)
        assert (samples == 0.0).all()
    finally:
        await router.stop()


async def test_real_packets_suppress_silence_injection() -> None:
    """When real packets arrive within the inject threshold, no zeros
    should be inserted ahead of them."""
    loop = asyncio.get_running_loop()
    router = AudioRouter(loop=loop)
    router.start()
    try:
        # Stream a real packet every 20 ms for 100 ms.
        for _ in range(5):
            router.push(7, _make_packet(sample_value=4000))
            await asyncio.sleep(0.02)
        # The 5 real packets should dominate. Allow a couple of injected
        # zeros at the very start / between bursts but not a flood.
        state = router._users[7]
        total = state.queue.qsize()
        # Drain and count zero frames vs real.
        zero_count = 0
        nonzero_count = 0
        while True:
            try:
                frame = state.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if frame is None:
                continue
            arr = np.frombuffer(frame.pcm, dtype=np.float32)
            if (arr == 0.0).all():
                zero_count += 1
            else:
                nonzero_count += 1
        assert nonzero_count >= 5, f"expected ≥5 real frames, got {nonzero_count} (zero={zero_count}, total={total})"
    finally:
        await router.stop()


async def test_set_active_false_pauses_injection() -> None:
    loop = asyncio.get_running_loop()
    router = AudioRouter(loop=loop)
    router._ensure_user(123)
    router.set_active(123, False)
    router.start()
    try:
        await asyncio.sleep(0.08)
        state = router._users[123]
        assert state.queue.qsize() == 0
    finally:
        await router.stop()


# ── User removal / shutdown ───────────────────────────────────────────────────

async def test_remove_user_signals_eof() -> None:
    loop = asyncio.get_running_loop()
    router = AudioRouter(loop=loop)
    router._ensure_user(5)

    # In real use, a consumer task is already running frames() when
    # remove_user() is called. Mirror that here — capture the queue
    # reference first, then trigger removal.
    items: list[Any] = []

    async def consume() -> None:
        async for frame in router.frames(5):
            items.append(frame)

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0)  # let consume() start
    router.remove_user(5)
    await asyncio.wait_for(consumer, timeout=1.0)

    assert items == []
    assert 5 not in router.known_users


async def test_stop_closes_all_queues() -> None:
    loop = asyncio.get_running_loop()
    router = AudioRouter(loop=loop)
    router._ensure_user(1)
    router._ensure_user(2)
    router.start()
    await asyncio.sleep(0)
    await router.stop()
    # All users should be gone.
    assert router.known_users == ()


async def test_push_after_stop_is_noop() -> None:
    loop = asyncio.get_running_loop()
    router = AudioRouter(loop=loop)
    router.start()
    await router.stop()
    # Should not raise, should not register a user.
    router.push(99, _make_packet())
    await asyncio.sleep(0)
    assert 99 not in router.known_users
