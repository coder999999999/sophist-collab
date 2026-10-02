"""Discord RPC integration — ground-truth speaker IDs from the local Discord client.

Discord's desktop client exposes a local IPC server on Windows named pipes
(`\\\\?\\pipe\\discord-ipc-N` for N in 0..9). Sophist connects to it, runs
the OAuth2 AUTHORIZE → token exchange → AUTHENTICATE handshake, subscribes
to voice events for the user's current voice channel, and reports who's
talking in real time.

When this is connected and Auto/On mode is active, the orchestrator skips
diarization on the loopback path — the speaker label comes from Discord
directly. No more Speaker_A guesswork, no more cross-speaker centroid
pollution.

Setup the user does:
1. Register a free app at https://discord.com/developers/applications
2. Add an OAuth2 redirect URI matching `discord.redirect_uri` in config
   (default `http://localhost` is fine; no browser ever loads it)
3. Paste Client ID + Client Secret into `config/config.yaml`
4. First Sophist run pops a Discord dialog: "Approve Sophist?" — click yes.
   Auto-approved silently on every subsequent run.

This module talks ONLY to the local Discord client + Discord's OAuth2 token
endpoint. It never calls the gateway/REST API for guild data — the events
themselves carry everything we need.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import msvcrt
import os
import queue
import struct
import threading
import time
import uuid
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
import structlog

from ..config import DiscordConfig
from ..event_bus import EventBus, Topics

logger = structlog.get_logger(__name__)

# A speaking entry with no SPEAKING_STOP counts as ongoing for at most this
# long. Discord sends STOP on every pause, so a real turn rarely runs this
# long without one; a lost STOP must not pin every later chunk on one person.
MAX_OPEN_SPEAKING_SECONDS = 45.0

# Backoff between automatic reconnect attempts after the RPC pipe drops
# (Discord restarted, updated, or hiccuped). Capped so a long outage still
# retries about once a minute.
RECONNECT_BACKOFF_SECONDS = (2.0, 5.0, 10.0, 30.0, 60.0)


def discord_speaker_label(user_id: str) -> str:
    """Stable speaker label for a Discord user, shared by the RPC and bot
    paths so a name learned late can be applied to earlier lines."""
    return f"Discord_{user_id}"


DISCORD_CDN = "https://cdn.discordapp.com"


def discord_avatar_url(
    user_id: str, avatar: str | None, discriminator: str | None = None
) -> str | None:
    """CDN URL for a user's avatar, or Discord's default icon when they have
    none. None when `user_id` is not a snowflake (nothing to point at)."""
    if not user_id.isdigit():
        return None
    if avatar:
        # PNG works for animated (a_) hashes too; the top bar wants a still.
        return f"{DISCORD_CDN}/avatars/{user_id}/{avatar}.png?size=64"
    if discriminator and discriminator != "0" and discriminator.isdigit():
        index = int(discriminator) % 5  # legacy Name#1234 accounts
    else:
        index = (int(user_id) >> 22) % 6
    return f"{DISCORD_CDN}/embed/avatars/{index}.png"

# ── Windows pipe peek via ctypes ────────────────────────────────────────────
# We need a way to ask "is there data available on this pipe right now?"
# without blocking, so the single I/O thread can interleave reads with writes
# from the asyncio side instead of parking in os.read() and starving the
# writer. Python's stdlib doesn't expose PeekNamedPipe, so we wire it via
# ctypes. Sophist is Windows-only (CLAUDE.md), so unconditional WinDLL is
# safe.
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_PeekNamedPipe = _kernel32.PeekNamedPipe
_PeekNamedPipe.restype = wintypes.BOOL
_PeekNamedPipe.argtypes = [
    wintypes.HANDLE,
    ctypes.c_void_p,  # lpBuffer (NULL — we only want the count)
    wintypes.DWORD,   # nBufferSize
    ctypes.POINTER(wintypes.DWORD),  # lpBytesRead
    ctypes.POINTER(wintypes.DWORD),  # lpTotalBytesAvail
    ctypes.POINTER(wintypes.DWORD),  # lpBytesLeftThisMessage
]


def _peek_pipe(pipe: Any) -> int:
    """Bytes available to read without blocking, or -1 if the pipe is broken."""
    try:
        handle = msvcrt.get_osfhandle(pipe.fileno())
    except (OSError, ValueError):
        return -1
    avail = wintypes.DWORD(0)
    if not _PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None):
        return -1
    return avail.value

# IPC frame opcodes — see https://discord.com/developers/docs/topics/rpc
OP_HANDSHAKE = 0
OP_FRAME = 1
OP_CLOSE = 2
OP_PING = 3
OP_PONG = 4

# Default OAuth scopes if config doesn't override. `rpc` covers basic
# connectivity; `rpc.voice.read` unlocks voice channel + speaking events.
_DEFAULT_SCOPES = ["rpc", "rpc.voice.read"]

# Where the Discord RPC access token is remembered between runs, so the
# "Authorize" dialog only appears once. Local to this Windows user; the token
# only grants read access to voice state through the local Discord client.
_TOKEN_CACHE = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Sophist", "discord_rpc_token.json"
)


def _load_cached_token(client_id: str, path: str = _TOKEN_CACHE) -> str | None:
    try:
        with open(path, encoding="utf-8") as fp:
            data = json.load(fp)
    except (OSError, ValueError):
        return None
    if data.get("client_id") != client_id:
        return None
    if float(data.get("expires_at") or 0) <= time.time() + 60:
        return None
    token = data.get("access_token")
    return token if isinstance(token, str) and token else None


def _save_cached_token(
    client_id: str, token: str, expires_in: float | None, path: str = _TOKEN_CACHE
) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(
                {
                    "client_id": client_id,
                    "access_token": token,
                    "expires_at": time.time() + float(expires_in or 7 * 24 * 3600),
                },
                fp,
            )
    except OSError as e:
        logger.warning("discord.token_cache_write_failed", error=str(e))


def _clear_cached_token(path: str = _TOKEN_CACHE) -> None:
    try:
        os.remove(path)
    except OSError:
        pass

_PIPE_BASE = r"\\.\pipe\discord-ipc-"
_TOKEN_URL = "https://discord.com/api/oauth2/token"

# Streamkit is Discord's official streamer-overlay tool. Its client_id is
# permanently allowlisted for `rpc.voice.read`, which is exactly the scope
# we need to attribute speakers. Reusing Streamkit's client_id is what
# trigg/Discover, overlayed, voice-channel-grabber, and the rest of the
# Discord-overlay ecosystem do — Discord has not blocked any of them.
#
# The trade-off: the user-facing Discord authorization dialog says
# "Authorize Streamkit?" instead of "Authorize Sophist?". This is gray-area
# but the working practice; the alternative is Discord's manual allowlist
# application (weeks-to-months, often rejected for non-partner apps).
#
# Critically, Streamkit also runs a public token-exchange endpoint that
# accepts just the auth code (no client_secret) — that's what makes this
# usable from a third-party app. Without it we couldn't AUTHENTICATE
# without Streamkit's secret, which Discord obviously doesn't share.
_STREAMKIT_CLIENT_ID = "207646673902501888"
_STREAMKIT_TOKEN_URL = "https://streamkit.discord.com/overlay/token"


# ── Connection layer ────────────────────────────────────────────────────────

class _ConnectionClosed(Exception):
    """Raised when the IPC peer hangs up mid-conversation."""


class _NeedsAuthorization(Exception):
    """An automatic reconnect found no usable cached token; only a click on
    Connect may pop Discord's Authorize dialog."""


@dataclass
class DiscordIPCConnection:
    """Async wrapper around a Windows named-pipe.

    A single daemon thread owns the pipe HANDLE and does ALL I/O. It polls
    PeekNamedPipe for incoming data (5 ms granularity), reads frames and
    pushes them to an asyncio queue, and drains an outgoing-frame queue
    populated by the asyncio writer.

    Why one thread instead of separate read + write threads: on Windows,
    two synchronous I/O calls on the same HANDLE from different threads
    serialize at the kernel level. A blocking ReadFile waiting for data
    holds an internal lock; a concurrent WriteFile can't proceed until
    the read completes. The previous design hit this every time — the
    HANDSHAKE write was queued behind the reader thread's never-completing
    ReadFile, Discord saw nothing within its 10 s window, and closed
    the pipe with "handshake timeout."
    """

    pipe: Any = None  # opened binary file handle (FileIO, buffering=0)
    _read_queue: asyncio.Queue[tuple[int, dict[str, Any]] | None] = field(
        default_factory=lambda: asyncio.Queue(maxsize=256)
    )
    # Outgoing frames queued by the asyncio side; drained by the io thread.
    # queue.Queue is thread-safe; we explicitly need cross-thread semantics
    # here (asyncio.Queue would not work since the io thread doesn't run in
    # the event loop).
    _write_queue: "queue.Queue[bytes | None]" = field(
        default_factory=lambda: queue.Queue()
    )
    _io_thread: threading.Thread | None = None
    _closed: bool = False

    @classmethod
    async def connect(cls) -> "DiscordIPCConnection":
        """Try discord-ipc-0 through discord-ipc-9, return the first that opens.

        IO contract: open with FileIO (`buffering=0`) so the underlying file
        object has no Python-level lock. All actual reads and writes go
        through `os.read(fileno)` / `os.write(fileno)` from a single thread,
        which means there's never any contention on either the Python file
        object OR the underlying Windows HANDLE.
        """
        last_err: OSError | None = None
        for i in range(10):
            path = f"{_PIPE_BASE}{i}"
            try:
                pipe = open(path, "r+b", buffering=0)
            except OSError as e:
                last_err = e
                continue
            logger.info("discord.ipc_connected", pipe_index=i)
            conn = cls(pipe=pipe)
            conn._start_io_thread()
            return conn
        raise ConnectionError(
            "No Discord IPC pipe found. Make sure the Discord desktop "
            f"client is running. Last error: {last_err}"
        )

    def _start_io_thread(self) -> None:
        loop = asyncio.get_running_loop()
        self._io_thread = threading.Thread(
            target=self._io_loop,
            args=(loop,),
            name="discord-ipc-io",
            daemon=True,
        )
        self._io_thread.start()

    def _io_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Single thread driving the pipe. Polls for data, drains writes."""
        try:
            while not self._closed:
                # 1. Drain outgoing writes first so HANDSHAKE goes out
                # promptly and Discord's 10 s timer never fires.
                wrote_anything = False
                try:
                    while True:
                        frame = self._write_queue.get_nowait()
                        if frame is None:
                            return  # shutdown sentinel
                        self._send_frame(frame)
                        wrote_anything = True
                except queue.Empty:
                    pass
                except _ConnectionClosed:
                    return

                # 2. Read whatever Discord has queued for us.
                avail = _peek_pipe(self.pipe)
                if avail < 0:
                    return  # pipe broken
                if avail >= 8:
                    header = self._read_exact_sync(8)
                    if header is None:
                        return
                    opcode, length = struct.unpack("<II", header)
                    payload_bytes = (
                        self._read_exact_sync(length) if length else b""
                    )
                    if payload_bytes is None:
                        return
                    try:
                        payload = json.loads(payload_bytes) if payload_bytes else {}
                    except json.JSONDecodeError as e:
                        logger.warning("discord.bad_frame", error=str(e))
                        continue
                    loop.call_soon_threadsafe(
                        self._safe_put, (opcode, payload)
                    )
                    continue  # skip the sleep — there may be more frames queued

                # 3. Idle: brief sleep to avoid burning a core. 5 ms wakes
                # us 200×/s which is more than fast enough to feel instant
                # against Discord's 10s handshake budget.
                if not wrote_anything:
                    time.sleep(0.005)
        except Exception as e:  # pragma: no cover — defensive
            logger.warning("discord.io_thread_crashed", error=str(e))
        finally:
            self._closed = True
            loop.call_soon_threadsafe(self._safe_put, None)

    def _send_frame(self, frame: bytes) -> None:
        try:
            fd = self.pipe.fileno()
            sent = 0
            while sent < len(frame):
                n = os.write(fd, frame[sent:])
                if n <= 0:
                    raise OSError("os.write returned 0 — pipe broken")
                sent += n
        except (OSError, ValueError) as e:
            self._closed = True
            raise _ConnectionClosed() from e

    def _read_exact_sync(self, n: int) -> bytes | None:
        try:
            fd = self.pipe.fileno()
        except (OSError, ValueError):
            return None
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = os.read(fd, n - len(buf))
            except (OSError, ValueError):
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _safe_put(self, item: tuple[int, dict[str, Any]] | None) -> None:
        try:
            self._read_queue.put_nowait(item)
        except asyncio.QueueFull:
            logger.warning("discord.read_queue_full")

    async def send(self, opcode: int, payload: dict[str, Any]) -> None:
        """Queue a frame for the io thread to send. Returns immediately."""
        if self._closed:
            raise _ConnectionClosed()
        data = json.dumps(payload).encode("utf-8")
        frame = struct.pack("<II", opcode, len(data)) + data
        self._write_queue.put(frame)
        logger.debug(
            "discord.frame_queued", opcode=opcode, bytes=len(frame),
        )

    async def recv(self) -> tuple[int, dict[str, Any]]:
        """Block until the next frame arrives. Raises _ConnectionClosed on EOF."""
        item = await self._read_queue.get()
        if item is None:
            raise _ConnectionClosed()
        return item

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # Wake the io thread so it sees the sentinel and exits promptly.
        try:
            self._write_queue.put_nowait(None)
        except Exception:
            pass
        try:
            self.pipe.close()
        except OSError:
            pass


# ── State tracking ──────────────────────────────────────────────────────────

@dataclass
class DiscordVoiceMember:
    """One member of the current voice channel."""

    user_id: str
    username: str
    global_name: str | None = None
    # Server-specific nickname, if set in the current guild.
    nick: str | None = None
    mute: bool = False
    deaf: bool = False
    # Avatar hash from the user object; None means the default icon.
    avatar: str | None = None
    discriminator: str | None = None

    @property
    def avatar_url(self) -> str | None:
        return discord_avatar_url(self.user_id, self.avatar, self.discriminator)

    @property
    def display(self) -> str:
        """Human-friendly label, preferring nickname → global_name → username."""
        if self.nick:
            return self.nick
        if self.global_name:
            return self.global_name
        return self.username


# Mode controls how aggressively we use Discord IDs.
DiscordMode = Literal["auto", "on", "off"]


@dataclass
class DiscordRPCClient:
    """Stateful Discord RPC manager.

    Lifecycle:
      await client.start()         # connect + authorize + subscribe
      client.speaker_during(...)   # called by orchestrator per VAD chunk
      client.snapshot()            # for /api/discord/state
      client.set_mode("auto"|"on"|"off")
      await client.stop()
    """

    config: DiscordConfig
    bus: EventBus
    # Public state — read-only from outside.
    mode: DiscordMode = "auto"
    connected: bool = False
    current_channel_id: str | None = None
    current_channel_name: str | None = None
    # The local Discord user (from the handshake), so the UI can put their
    # own avatar on "You" turns.
    self_user_id: str | None = None
    # The server the voice channel belongs to, and its channel names. Read
    # once per server for the brain's room lexicon (names the speech-to-text
    # tends to mishear); kept after leaving the channel.
    guild_id: str | None = None
    guild_name: str | None = None
    guild_channel_names: list[str] = field(default_factory=list)
    # user_id → member
    members: dict[str, DiscordVoiceMember] = field(default_factory=dict)
    # user_id → monotonic timestamp of last SPEAKING_START still in flight
    # (entries removed on SPEAKING_STOP). Used to detect currently-active
    # speakers in snapshot() — distinct from the duration-tracking history
    # below.
    _speaking_starts: dict[str, float] = field(default_factory=dict)
    # Recent SPEAKING events with both start and end timestamps. Each entry
    # is [start_ts, end_ts_or_None, user_id]. end_ts=None means the user is
    # still speaking (no SPEAKING_STOP yet). On SPEAKING_STOP we fill in
    # end_ts. Blip events (end_ts - start_ts < blip_filter_seconds) are
    # removed entirely on STOP so they never enter attribution math.
    _speaking_history: list[list[Any]] = field(default_factory=list)
    _history_cap: int = 200

    # Internal connection / task management.
    _conn: DiscordIPCConnection | None = None
    _http: httpx.AsyncClient | None = None
    _access_token: str | None = None
    _pending: dict[str, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    _event_task: asyncio.Task[None] | None = None
    _stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    # Set in start() based on whether config provides a client_id.
    _using_streamkit: bool = False
    _client_id: str = ""
    # Human-readable reason the last start() failed, for the UI chip.
    last_error: str | None = None
    # Attribution diagnostics (surfaced in logs + snapshot).
    attribution_hits: int = 0
    attribution_misses: dict[str, int] = field(default_factory=dict)
    speaking_events: int = 0
    _last_miss_log: float = 0.0
    _last_member_refresh: float = 0.0
    connecting: bool = False
    _start_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # user_id → last display name seen. Unlike `members`, never cleared by a
    # disconnect or channel refresh, so a name once learned is not lost.
    _known_names: dict[str, str] = field(default_factory=dict)
    # user_ids handed out with a placeholder name ("Discord user …1234")
    # because their voice state hadn't arrived yet.
    _placeholder_ids: set[str] = field(default_factory=set)
    # (user_id, display) renames waiting to go out as speaker.renamed.
    _pending_renames: list[tuple[str, str]] = field(default_factory=list)
    _reconnect_task: asyncio.Task[None] | None = None
    _needs_authorization: bool = False
    reconnecting: bool = False
    # Serializes channel (re)selection: the VOICE_CHANNEL_SELECT event and
    # the member refresh both rewrite channel + member state.
    _channel_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _background: set[asyncio.Task[None]] = field(default_factory=set)

    def __post_init__(self) -> None:
        # Honor configured default. Caller can later flip with set_mode().
        self.mode = self.config.default_mode

    # ── Public API ──────────────────────────────────────────────────────────

    async def start(self, interactive: bool = True) -> None:
        """Connect to Discord IPC + authorize + subscribe. Idempotent and
        safe to call again after a failure (e.g. the user dismissed the
        Authorize dialog): the UI's Connect button and capture start retry.

        `interactive=False` (automatic reconnects) only uses the cached
        token and never pops Discord's Authorize dialog on its own."""
        if self.connected or self._start_lock.locked():
            return
        async with self._start_lock:
            self.connecting = True
            await self._publish_state()
            try:
                await self._start_locked(interactive)
            finally:
                self.connecting = False
                await self._publish_state()

    async def _start_locked(self, interactive: bool = True) -> None:
        if self.connected:
            return
        if not self.config.enabled:
            logger.info("discord.disabled_by_config")
            return
        # Empty client_id → fall back to Streamkit's allowlisted client_id.
        # This is the path that "just works" without the user registering
        # anything on Discord's developer portal. The cost is that the
        # consent dialog says "Authorize Streamkit?" — documented above
        # at _STREAMKIT_CLIENT_ID.
        if self.config.client_id and not self.config.client_secret:
            logger.warning(
                "discord.missing_credentials",
                hint=(
                    "client_id is set but client_secret is missing. "
                    "Either provide both (custom Discord app) or clear "
                    "client_id to use Streamkit mode (no setup needed)."
                ),
            )
            return
        self._using_streamkit = not self.config.client_id
        self._client_id = (
            _STREAMKIT_CLIENT_ID if self._using_streamkit
            else self.config.client_id
        )
        logger.info(
            "discord.starting",
            mode="streamkit" if self._using_streamkit else "custom_app",
            client_id=self._client_id,
        )
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=15.0)

        try:
            self._conn = await DiscordIPCConnection.connect()
            await self._handshake()
            # Start the event loop BEFORE auth + subscribe: those steps use
            # _request(), which needs the loop to dispatch command responses
            # via the nonce → future map. The loop is no-op until we
            # actually subscribe, so racing it here is safe.
            self._event_task = asyncio.create_task(self._event_loop())
            try:
                await self._authorize_and_authenticate(interactive)
                await self._subscribe_global()
                # Try to pick up the currently-selected voice channel right
                # away rather than waiting for the next VOICE_CHANNEL_SELECT.
                await self._refresh_selected_channel()
            except Exception:
                # Boot failed mid-way — tear down the event loop and bubble.
                if self._event_task and not self._event_task.done():
                    self._event_task.cancel()
                    try:
                        await self._event_task
                    except (asyncio.CancelledError, Exception):
                        pass
                self._event_task = None
                raise
            self.connected = True
            self.last_error = None
            await self._publish_state()
            logger.info(
                "discord.ready",
                channel=self.current_channel_name,
                members=len(self.members),
            )
        except Exception as e:
            logger.warning("discord.start_failed", error=str(e) or type(e).__name__)
            self.last_error = _friendly_rpc_error(e)
            self._needs_authorization = isinstance(e, _NeedsAuthorization)
            await self._cleanup_connection()

    async def stop(self) -> None:
        self._stop_event.set()
        if self._reconnect_task:
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reconnect_task = None
        if self._event_task:
            self._event_task.cancel()
            try:
                await self._event_task
            except (asyncio.CancelledError, Exception):
                pass
            self._event_task = None
        await self._cleanup_connection()
        if self._http:
            await self._http.aclose()
            self._http = None

    def set_mode(self, mode: DiscordMode) -> None:
        if mode not in ("auto", "on", "off"):
            raise ValueError(f"Invalid Discord mode: {mode}")
        self.mode = mode
        logger.info("discord.mode_changed", mode=mode)

    def is_active(self) -> bool:
        """Should the orchestrator USE Discord IDs right now?

        Requires `connected` regardless of mode — without a live RPC
        connection we have no speaker data, so "on" mode would just tag
        every utterance with a fake "unknown" label. Better to fall back
        to the embedding pipeline silently.
        """
        if self.mode == "off":
            return False
        if not self.connected:
            return False
        if self.mode == "on":
            # Force-on: even without a current speaker, caller can use
            # "Discord_unknown" rather than embedding diarization.
            return True
        # Auto: require both connected AND in a voice channel.
        return self.current_channel_id is not None

    def _remote_speaking(self) -> list[list[Any]]:
        """Speaking history minus our own user. Attribution is for loopback
        audio, which never contains our own voice (Discord doesn't play it
        back; the mic path names it). Counting it made every line we talked
        over look like two speakers and split it into pieces."""
        return [e for e in self._speaking_history if e[2] != self.self_user_id]

    def speakers_during(
        self, window_end_monotonic: float, window_duration_seconds: float, min_overlap_seconds: float = 0.3
    ) -> list[str]:
        """User ids who spoke at least `min_overlap_seconds` inside the window."""
        window_start = window_end_monotonic - window_duration_seconds
        overlap: dict[str, float] = {}
        for start, end, uid in self._remote_speaking():
            actual_end = end if end is not None else min(window_end_monotonic, start + MAX_OPEN_SPEAKING_SECONDS)
            o = min(actual_end, window_end_monotonic) - max(start, window_start)
            if o > 0:
                overlap[uid] = overlap.get(uid, 0.0) + o
        return [uid for uid, secs in overlap.items() if secs >= min_overlap_seconds]

    def lit_during(self, window_end_monotonic: float, window_duration_seconds: float) -> list[str]:
        """Speaking bursts touching the window, for logs: "name inside/length s",
        where `inside` is the part within the window and `length` the whole
        burst ("+" while still open). Blips already dropped never show."""
        window_start = window_end_monotonic - window_duration_seconds
        out: list[str] = []
        for start, end, uid in self._remote_speaking():
            actual_end = end if end is not None else min(window_end_monotonic, start + MAX_OPEN_SPEAKING_SECONDS)
            inside = min(actual_end, window_end_monotonic) - max(start, window_start)
            if inside <= 0:
                continue
            member = self.members.get(uid)
            name = member.display if member else self._known_names.get(uid, f"…{uid[-4:]}")
            out.append(f"{name} {inside:.2f}/{actual_end - start:.2f}{'+' if end is None else ''}s")
        return out

    def speaker_during(
        self,
        window_end_monotonic: float,
        window_duration_seconds: float | None = None,
        lookback_seconds: float | None = None,
    ) -> DiscordVoiceMember | None:
        """Best-guess speaker for a VAD chunk that ended at `window_end`.

        Computes, for each Discord user, how many seconds of overlap they
        had with the chunk's actual time window (chunk_start, window_end].
        Returns the user with the most overlap. This handles three cases
        cleanly that the old "most-recently-lit-up" heuristic got wrong:

        * Mid-monologue blip: Person A talks 10 s, Person B's mic blips
          for 200 ms in the middle. A has ~10 s of overlap, B has ~0.2 s.
          A wins. (Blips < blip_filter_seconds are also dropped on STOP,
          so they don't even reach this comparison.)
        * Sustained overlap: A talks 5 s, B starts 1 s before A finished
          and keeps going. Both have real overlap; the comparison picks
          whichever side dominated the chunk's audio, not whoever was
          freshest.
        * Just-finished speaker: A stopped 0.5 s before the chunk ended
          but spoke for 4 s within the chunk. A still wins on overlap.

        `window_duration_seconds` defaults to `speaker_attribution_window_seconds`
        (a conservative 10 s "what happened lately") when the caller doesn't
        know the chunk length. The orchestrator passes the real chunk
        duration when it knows it.
        """
        # Resolve the window. window_end - window_duration is the start.
        duration = (
            window_duration_seconds
            if window_duration_seconds is not None
            else (lookback_seconds or self.config.speaker_attribution_window_seconds)
        )
        window_start = window_end_monotonic - duration

        # Tally overlap per user across the history. Still-open entries
        # (end_ts is None) are treated as ending "now" (= window_end), but
        # never longer than MAX_OPEN_SPEAKING_SECONDS: an entry whose STOP
        # was lost would otherwise win every chunk from then on.
        overlap_per_user: dict[str, float] = {}
        for start, end, uid in self._remote_speaking():
            actual_end = end if end is not None else min(window_end_monotonic, start + MAX_OPEN_SPEAKING_SECONDS)
            # Intersection with [window_start, window_end].
            o_start = max(start, window_start)
            o_end = min(actual_end, window_end_monotonic)
            if o_end > o_start:
                overlap_per_user[uid] = overlap_per_user.get(uid, 0.0) + (o_end - o_start)

        if not overlap_per_user:
            self._note_miss("no_speaking_event_in_window")
            return None

        # Winner = user with the most cumulative speaking time within the
        # window. Ties broken by user id for determinism.
        winner_uid = max(
            overlap_per_user.keys(),
            key=lambda u: (overlap_per_user[u], u),
        )
        # The winner has to actually cover the line. A short blip "wins"
        # when the real speaker has no entry yet (already talking when we
        # connected): better no name than the wrong one.
        required = min(
            self.config.attribution_min_overlap_seconds,
            self.config.attribution_min_coverage * duration,
        )
        if overlap_per_user[winner_uid] < required:
            self._note_miss("low_coverage")
            return None
        member = self.members.get(winner_uid)
        if member is None:
            # Discord says this user is talking but we never saw their voice
            # state (joined while events were missed). Still attribute to
            # them, and refresh the member list to learn their name.
            # Prefer a name learned earlier (before a reconnect or refresh
            # emptied `members`); otherwise a placeholder that gets renamed
            # as soon as the voice state arrives.
            self._note_miss("unknown_member")
            self._schedule_member_refresh()
            known = self._known_names.get(winner_uid)
            if known is None:
                self._placeholder_ids.add(winner_uid)
            member = DiscordVoiceMember(
                user_id=winner_uid, username=known or f"Discord user …{winner_uid[-4:]}"
            )
        self.attribution_hits += 1
        return member

    def _note_miss(self, reason: str) -> None:
        self.attribution_misses[reason] = self.attribution_misses.get(reason, 0) + 1
        now = self._now()
        if now - self._last_miss_log >= 15.0:
            self._last_miss_log = now
            logger.info(
                "discord.attribution_miss",
                reason=reason,
                hits=self.attribution_hits,
                misses=dict(self.attribution_misses),
                speaking_events=self.speaking_events,
                members=len(self.members),
            )

    def _schedule_member_refresh(self) -> None:
        now = self._now()
        if now - self._last_member_refresh < 20.0 or not self.connected:
            return
        self._last_member_refresh = now
        try:
            asyncio.get_running_loop().create_task(self._refresh_selected_channel())
        except RuntimeError:
            pass

    def snapshot(self) -> dict[str, Any]:
        """For /api/discord/state and the dev console."""
        return {
            "enabled": self.config.enabled,
            "connected": self.connected,
            "connecting": self.connecting,
            "last_error": self.last_error,
            "attribution": {
                "hits": self.attribution_hits,
                "misses": dict(self.attribution_misses),
                "speaking_events": self.speaking_events,
            },
            "reconnecting": self.reconnecting,
            "mode": self.mode,
            "is_active": self.is_active(),
            "channel_id": self.current_channel_id,
            "channel_name": self.current_channel_name,
            "self_id": self.self_user_id,
            "guild_name": self.guild_name,
            "guild_channels": list(self.guild_channel_names),
            "members": [
                {
                    "user_id": m.user_id,
                    "username": m.username,
                    "display": m.display,
                    "avatar_url": m.avatar_url,
                    "speaking": m.user_id in self._speaking_starts,
                    "mute": m.mute,
                    "deaf": m.deaf,
                }
                for m in self.members.values()
            ],
        }

    # ── Handshake / auth flow ───────────────────────────────────────────────

    async def _handshake(self) -> None:
        assert self._conn is not None
        await self._conn.send(
            OP_HANDSHAKE, {"v": 1, "client_id": self._client_id}
        )
        opcode, payload = await self._conn.recv()
        if opcode != OP_FRAME or payload.get("evt") != "READY":
            raise RuntimeError(f"Unexpected handshake response: {opcode} {payload!r}")
        user = (payload.get("data") or {}).get("user") or {}
        self.self_user_id = str(user["id"]) if user.get("id") else None
        logger.debug("discord.handshake_ready", user=user)

    async def _authorize_and_authenticate(self, interactive: bool = True) -> None:
        # Step 1: AUTHORIZE — Discord pops the consent dialog (only on first
        # ever connect for this app+user pair; silent thereafter).
        #
        # NB: redirect_uri is NOT a documented argument of the RPC AUTHORIZE
        # command and Discord rejects requests that include it ("Redirect
        # URI cannot be used in the RPC OAuth2 Authorization flow"). Discord
        # implicitly picks one of the URIs registered on the OAuth2 page to
        # bind the issued code to. The misleading "Missing redirect_uri"
        # error you get here actually means the app has NO redirect URIs
        # registered at all — add http://localhost on the Discord app's
        # OAuth2 → Redirects page. The token-exchange step below DOES pass
        # redirect_uri because Discord's /api/oauth2/token endpoint follows
        # the standard OAuth2 spec and requires it.
        cached = _load_cached_token(self._client_id)
        if cached:
            try:
                await self._request("AUTHENTICATE", args={"access_token": cached})
                self._access_token = cached
                logger.info("discord.authenticated_from_cache")
                return
            except Exception as e:
                logger.info("discord.cached_token_rejected", error=str(e))
                _clear_cached_token()
        if not interactive:
            raise _NeedsAuthorization()
        scopes = self.config.scopes or _DEFAULT_SCOPES
        logger.info(
            "discord.authorize_request",
            scopes=scopes,
            mode="streamkit" if self._using_streamkit else "custom_app",
        )
        auth_resp = await self._request(
            "AUTHORIZE",
            args={"client_id": self._client_id, "scopes": scopes},
            timeout=120.0,  # waits for the user to click Authorize in Discord
        )
        code = auth_resp.get("data", {}).get("code")
        if not code:
            raise RuntimeError(f"AUTHORIZE returned no code: {auth_resp!r}")

        # Step 2: exchange the code for an access token.
        # ─ Streamkit path: POST {code} to Streamkit's public endpoint. No
        #   client_secret needed; Streamkit's server owns it and the
        #   endpoint is publicly callable. This is the standard pattern
        #   used by every Discord-overlay app on GitHub.
        # ─ Custom-app path: standard OAuth2 token exchange on Discord's
        #   own endpoint. Requires client_secret + matching redirect_uri.
        assert self._http is not None
        if self._using_streamkit:
            token_resp = await self._http.post(
                _STREAMKIT_TOKEN_URL,
                json={"code": code},
            )
        else:
            token_resp = await self._http.post(
                _TOKEN_URL,
                data={
                    "client_id": self._client_id,
                    "client_secret": self.config.client_secret,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self.config.redirect_uri,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        if token_resp.status_code != 200:
            raise RuntimeError(
                f"Token exchange failed ({token_resp.status_code}): {token_resp.text}"
            )
        token_data = token_resp.json()
        self._access_token = token_data.get("access_token")
        if not self._access_token:
            raise RuntimeError(f"Token response missing access_token: {token_data!r}")

        # Step 3: AUTHENTICATE the RPC connection with the token.
        await self._request(
            "AUTHENTICATE", args={"access_token": self._access_token}
        )
        _save_cached_token(self._client_id, self._access_token, token_data.get("expires_in"))
        logger.debug("discord.authenticated")

    async def _subscribe_global(self) -> None:
        # Channel change — fires whenever the user joins/leaves/switches voice channels.
        await self._request("SUBSCRIBE", evt="VOICE_CHANNEL_SELECT")

    async def _refresh_selected_channel(self) -> None:
        """Ask Discord for the current voice channel; if the user's in one,
        subscribe to its per-channel events. Called once at startup; otherwise
        we wait for VOICE_CHANNEL_SELECT to fire."""
        try:
            resp = await self._request("GET_SELECTED_VOICE_CHANNEL")
        except Exception as e:
            logger.warning("discord.get_selected_channel_failed", error=str(e))
            return
        data = resp.get("data") or {}
        if not data:
            return
        await self._handle_channel_select(data)

    # ── Event loop + dispatch ───────────────────────────────────────────────

    async def _event_loop(self) -> None:
        assert self._conn is not None
        try:
            while not self._stop_event.is_set():
                opcode, payload = await self._conn.recv()
                if opcode == OP_PING:
                    await self._conn.send(OP_PONG, payload)
                    continue
                if opcode != OP_FRAME:
                    continue
                await self._dispatch_frame(payload)
        except _ConnectionClosed:
            logger.info("discord.connection_closed")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("discord.event_loop_crashed", error=str(e))
        finally:
            # Only a connection that finished booting gets auto-reconnected;
            # a failure mid-start() is reported by start() itself.
            was_connected = self.connected
            self.connected = False
            self.current_channel_id = None
            self.current_channel_name = None
            self.members.clear()
            self._close_open_speaking()
            if was_connected and not self._stop_event.is_set():
                self._schedule_reconnect()
            await self._publish_state()

    def _schedule_reconnect(self) -> None:
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.get_running_loop().create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        """Bring a dropped RPC connection back without the user noticing.
        Without this, one Discord restart silently degraded every later line
        to embedding diarization ("Speaker 0", "Speaker 1") for the rest of
        the session."""
        self.reconnecting = True
        attempt = 0
        try:
            while not self.connected and not self._stop_event.is_set():
                delay = RECONNECT_BACKOFF_SECONDS[min(attempt, len(RECONNECT_BACKOFF_SECONDS) - 1)]
                attempt += 1
                logger.info("discord.reconnect_scheduled", attempt=attempt, delay_s=delay)
                await asyncio.sleep(delay)
                if self.connected or self._stop_event.is_set():
                    break
                await self._cleanup_connection()
                await self.start(interactive=False)
                if self._needs_authorization:
                    logger.warning("discord.reconnect_needs_authorization")
                    break
            if self.connected:
                logger.info("discord.reconnected", attempts=attempt)
        finally:
            self.reconnecting = False
            await self._publish_state()

    async def _dispatch_frame(self, payload: dict[str, Any]) -> None:
        cmd = payload.get("cmd")
        evt = payload.get("evt")
        nonce = payload.get("nonce")
        # Responses to outgoing commands carry our nonce — fulfill the future.
        if nonce and nonce in self._pending:
            future = self._pending.pop(nonce)
            if evt == "ERROR":
                future.set_exception(
                    RuntimeError(
                        f"RPC error for {cmd}: {payload.get('data', {}).get('message', payload)}"
                    )
                )
            else:
                future.set_result(payload)
            return
        # Otherwise it's an unsolicited event dispatch.
        if cmd != "DISPATCH" or not evt:
            return
        data = payload.get("data") or {}
        if evt == "VOICE_CHANNEL_SELECT":
            self._spawn_channel_select(data)
        elif evt == "VOICE_STATE_CREATE" or evt == "VOICE_STATE_UPDATE":
            self._handle_voice_state(data)
            await self._flush_renames()
            await self._publish_state()
        elif evt == "VOICE_STATE_DELETE":
            self._handle_voice_state_delete(data)
            await self._publish_state()
        elif evt == "SPEAKING_START":
            self._handle_speaking_start(data)
            await self._publish_state()
        elif evt == "SPEAKING_STOP":
            self._handle_speaking_stop(data)
            await self._publish_state()

    def _spawn_channel_select(self, data: dict[str, Any]) -> None:
        """Handle VOICE_CHANNEL_SELECT off the event loop.

        The handler issues RPC requests (SUBSCRIBE, GET_CHANNEL) whose
        replies are read by `_event_loop`. Awaiting it inside
        `_dispatch_frame` blocked that loop on itself: every request timed
        out (~16 x 30 s), SPEAKING events stopped flowing, the member list
        stayed empty, and every later line lost its Discord name. Discord
        sends this event mid-call on voice reconnects and server moves."""
        task = asyncio.get_running_loop().create_task(
            self._handle_channel_select(data, resubscribe=True)
        )
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _handle_channel_select(
        self, data: dict[str, Any], resubscribe: bool = False
    ) -> None:
        # Two source shapes hit this method:
        #   * VOICE_CHANNEL_SELECT event payload — `{channel_id, guild_id}`
        #   * GET_SELECTED_VOICE_CHANNEL response — a full Channel object
        #     keyed by `id`, with `name` and inline `voice_states`.
        # Accept both. If voice_states came inline we use them and skip the
        # extra GET_CHANNEL round-trip.
        #
        # Must never be awaited from `_event_loop` (see _spawn_channel_select).
        async with self._channel_lock:
            new_channel_id = data.get("channel_id") or data.get("id")
            same_channel = bool(new_channel_id) and new_channel_id == self.current_channel_id
            if not same_channel:
                # Unsubscribe from old channel's per-channel events if we had one.
                if self.current_channel_id:
                    await self._unsubscribe_channel(self.current_channel_id)
                self.current_channel_id = new_channel_id
                self.current_channel_name = data.get("name")
                self.members.clear()
                self._close_open_speaking()
            elif data.get("name"):
                self.current_channel_name = data.get("name")
            if new_channel_id:
                # Same channel: a member refresh, or Discord re-announcing
                # after a voice reconnect. Keep who's talking and the member
                # list; only re-subscribe when Discord itself re-announced.
                if not same_channel or resubscribe:
                    await self._subscribe_channel(new_channel_id)
                # If GET_SELECTED_VOICE_CHANNEL handed us voice_states inline,
                # populate from them — otherwise issue GET_CHANNEL.
                inline_states = data.get("voice_states") or []
                if inline_states:
                    self._replace_members(inline_states)
                else:
                    await self._fetch_channel_members(new_channel_id)
                logger.info(
                    "discord.joined_channel" if not same_channel else "discord.channel_refreshed",
                    channel_id=new_channel_id,
                    channel_name=self.current_channel_name,
                    members=len(self.members),
                )
            else:
                logger.info("discord.left_channel")
            guild_id = data.get("guild_id")
            if guild_id and guild_id != self.guild_id:
                self.guild_id = guild_id
                self._spawn_guild_fetch(guild_id)
            await self._flush_renames()
            await self._publish_state()

    def _spawn_guild_fetch(self, guild_id: str) -> None:
        """Read the server's name and channel names in the background: the
        lexicon can wait, speaker attribution can't."""
        task = asyncio.get_running_loop().create_task(self._fetch_guild_names(guild_id))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _fetch_guild_names(self, guild_id: str) -> None:
        # GET_GUILD / GET_CHANNELS need only the `rpc` scope we already hold.
        # A failure costs the brain some vocabulary, nothing else.
        try:
            guild = await self._request("GET_GUILD", args={"guild_id": guild_id}, timeout=10.0)
            channels = await self._request("GET_CHANNELS", args={"guild_id": guild_id}, timeout=10.0)
        except Exception as e:
            logger.warning("discord.guild_names_failed", guild_id=guild_id, error=str(e))
            return
        if guild_id != self.guild_id:
            return  # moved to another server meanwhile
        name = (guild.get("data") or {}).get("name")
        self.guild_name = name if isinstance(name, str) and name else None
        rows = (channels.get("data") or {}).get("channels") or []
        self.guild_channel_names = [
            c["name"] for c in rows if isinstance(c, dict) and isinstance(c.get("name"), str)
        ]
        logger.info("discord.guild_names", guild=self.guild_name, channels=len(self.guild_channel_names))
        await self._publish_state()

    async def _subscribe_channel(self, channel_id: str) -> None:
        """Subscribe to all per-channel events. Retries each event up to
        3 times because a single SUBSCRIBE timeout on SPEAKING_START is
        enough to break speaker attribution for the entire channel — every
        subsequent audio chunk becomes "Discord_unknown" because we never
        receive who started speaking. Better to spend 2-3 extra seconds at
        join time than silently lose attribution forever."""
        failed_events: list[str] = []
        for evt in (
            "VOICE_STATE_CREATE",
            "VOICE_STATE_UPDATE",
            "VOICE_STATE_DELETE",
            "SPEAKING_START",
            "SPEAKING_STOP",
        ):
            success = False
            last_error: str | None = None
            for attempt in range(3):
                try:
                    await self._request(
                        "SUBSCRIBE", evt=evt, args={"channel_id": channel_id}
                    )
                    success = True
                    if attempt > 0:
                        logger.info(
                            "discord.subscribe_retry_succeeded",
                            evt=evt, attempt=attempt + 1,
                        )
                    break
                except Exception as e:
                    last_error = str(e)
                    if attempt < 2:
                        # Brief backoff; Discord IPC is local so this is
                        # almost always a transient pipe-busy state.
                        await asyncio.sleep(0.5 * (attempt + 1))
            if not success:
                logger.warning(
                    "discord.subscribe_failed",
                    evt=evt, error=last_error, attempts=3,
                )
                failed_events.append(evt)
        if failed_events:
            # Loud — without these we silently degrade to Discord_unknown
            # for every chunk and the user has no idea why.
            logger.warning(
                "discord.partial_subscription",
                channel_id=channel_id,
                failed=failed_events,
                impact=(
                    "Discord speaker attribution will be degraded for this "
                    "channel; chunks will fall back to Discord_unknown / "
                    "embedding diarization. Often resolves by leaving and "
                    "rejoining the voice channel."
                ),
            )

    async def _unsubscribe_channel(self, channel_id: str) -> None:
        for evt in (
            "VOICE_STATE_CREATE",
            "VOICE_STATE_UPDATE",
            "VOICE_STATE_DELETE",
            "SPEAKING_START",
            "SPEAKING_STOP",
        ):
            try:
                await self._request(
                    "UNSUBSCRIBE", evt=evt, args={"channel_id": channel_id}
                )
            except Exception:
                # Discord sometimes returns "not subscribed" if we missed an event;
                # not worth surfacing.
                pass

    async def _fetch_channel_members(self, channel_id: str) -> None:
        """GET_CHANNEL returns the voice channel with its current member list."""
        try:
            resp = await self._request(
                "GET_CHANNEL", args={"channel_id": channel_id}
            )
        except Exception as e:
            logger.warning("discord.get_channel_failed", error=str(e))
            return
        data = resp.get("data") or {}
        if data.get("name"):
            self.current_channel_name = data.get("name")
        self._replace_members(data.get("voice_states", []) or [])

    def _replace_members(self, voice_states: list[dict[str, Any]]) -> None:
        """Rebuild `members` from an authoritative list, keeping the objects
        of people still present so nothing flickers mid-attribution."""
        previous = self.members
        self.members = {}
        for vs in voice_states:
            uid = (vs.get("user") or {}).get("id")
            if uid and uid in previous:
                self.members[uid] = previous[uid]
            self._handle_voice_state(vs)

    def _handle_voice_state(self, data: dict[str, Any]) -> None:
        user = data.get("user") or {}
        user_id = user.get("id")
        if not user_id:
            return
        member = self.members.get(user_id) or DiscordVoiceMember(
            user_id=user_id, username=user.get("username", user_id)
        )
        member.username = user.get("username", member.username)
        if "global_name" in user:
            member.global_name = user.get("global_name")
        if "avatar" in user:
            member.avatar = user.get("avatar")
        if "discriminator" in user:
            member.discriminator = user.get("discriminator")
        if "nick" in data and data.get("nick"):
            member.nick = data.get("nick")
        voice = data.get("voice_state") or {}
        member.mute = bool(voice.get("mute") or voice.get("self_mute"))
        member.deaf = bool(voice.get("deaf") or voice.get("self_deaf"))
        self.members[user_id] = member
        self._remember_name(user_id, member.display)

    def _remember_name(self, user_id: str, display: str) -> None:
        """Cache the name, and queue a speaker.renamed when earlier lines
        went out under a placeholder or an older name."""
        previous = self._known_names.get(user_id)
        self._known_names[user_id] = display
        if user_id in self._placeholder_ids or (previous is not None and previous != display):
            self._placeholder_ids.discard(user_id)
            self._pending_renames.append((user_id, display))

    async def _flush_renames(self) -> None:
        renames, self._pending_renames = self._pending_renames, []
        for user_id, display in renames:
            logger.info("discord.speaker_renamed", user_id=user_id, display=display)
            try:
                await self.bus.publish(
                    Topics.SPEAKER_RENAMED,
                    {"speaker_label": discord_speaker_label(user_id), "display_name": display},
                )
            except Exception as e:  # pragma: no cover
                logger.warning("discord.rename_publish_failed", error=str(e))

    def _handle_voice_state_delete(self, data: dict[str, Any]) -> None:
        user = data.get("user") or {}
        uid = user.get("id")
        if uid:
            self.members.pop(uid, None)
            self._close_open_speaking(uid)

    def _handle_speaking_start(self, data: dict[str, Any]) -> None:
        uid = data.get("user_id")
        if not uid:
            return
        # Use a single shared "now" for the timestamp store and the history
        # entry so they stay consistent.
        now = self._now()
        self.speaking_events += 1
        if uid in self._speaking_starts:
            # Duplicate START (Discord resends on resubscribe): the open
            # entry already covers it. A second one would never be closed.
            return
        self._speaking_starts[uid] = now
        # Append a still-open entry: end_ts will be set on SPEAKING_STOP, or
        # treated as "now" by attribution math while still open.
        self._speaking_history.append([now, None, uid])
        if len(self._speaking_history) > self._history_cap:
            # Drop the oldest ~10% in one go so we don't slice on every event.
            self._speaking_history = self._speaking_history[-self._history_cap:]

    def _handle_speaking_stop(self, data: dict[str, Any]) -> None:
        uid = data.get("user_id")
        if not uid:
            return
        start_ts = self._speaking_starts.pop(uid, None)
        now = self._now()
        if start_ts is None:
            # START state was cleared (leave, channel switch) but the entry
            # may still be open; close it rather than leave it running.
            self._close_open_speaking(uid, now)
            return
        # Find the still-open history entry for this user and close it.
        # Scan from the tail since the matching START is almost always the
        # most recent event we recorded.
        for entry in reversed(self._speaking_history):
            if entry[2] == uid and entry[1] is None:
                entry[1] = now
                # Drop blips: if the burst was shorter than the configured
                # threshold, remove it from history entirely. Without this,
                # a 150 ms mic flicker shows up identically to a 5 s turn
                # when computing chunk overlap, and blippers steal credit
                # for chunks where the real speaker was someone else.
                if (now - start_ts) < self.config.blip_filter_seconds:
                    self._speaking_history.remove(entry)
                break

    def _close_open_speaking(self, uid: str | None = None, now: float | None = None) -> None:
        """Forget START state and close still-open history entries, for one
        user or everyone."""
        end = self._now() if now is None else now
        if uid is None:
            self._speaking_starts.clear()
        else:
            self._speaking_starts.pop(uid, None)
        for entry in self._speaking_history:
            if entry[1] is None and (uid is None or entry[2] == uid):
                entry[1] = end

    # ── Helpers ─────────────────────────────────────────────────────────────

    def _now(self) -> float:
        # Wrapper so tests can monkey-patch.
        return time.monotonic()

    async def _request(
        self,
        cmd: str,
        args: dict[str, Any] | None = None,
        evt: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Send a command and await its response (matched by nonce)."""
        assert self._conn is not None
        nonce = str(uuid.uuid4())
        payload: dict[str, Any] = {"cmd": cmd, "nonce": nonce}
        if args is not None:
            payload["args"] = args
        if evt is not None:
            payload["evt"] = evt
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[nonce] = future
        try:
            await self._conn.send(OP_FRAME, payload)
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError as e:
            self._pending.pop(nonce, None)
            raise RuntimeError(f"Discord RPC command {cmd} timed out") from e
        except Exception:
            self._pending.pop(nonce, None)
            raise

    async def _publish_state(self) -> None:
        try:
            await self.bus.publish(Topics.DISCORD_STATE, self.snapshot())
        except Exception as e:  # pragma: no cover
            logger.warning("discord.publish_failed", error=str(e))

    async def _cleanup_connection(self) -> None:
        self.connected = False
        # Fail any outstanding requests.
        for future in self._pending.values():
            if not future.done():
                future.set_exception(_ConnectionClosed())
        self._pending.clear()
        if self._conn is not None:
            await self._conn.close()
            self._conn = None


def _friendly_rpc_error(e: Exception) -> str:
    if isinstance(e, _NeedsAuthorization):
        return "Lost the Discord connection and it needs approval again. Click Connect, then approve 'Streamkit' in Discord."
    msg = str(e)
    low = msg.lower()
    if "cancelled authorization" in low or "canceled authorization" in low:
        return (
            "Authorization was cancelled in Discord. Click Connect and approve "
            "'Streamkit' in the Discord window."
        )
    if "timed out" in low:
        return "Discord didn't answer. Click Connect, then approve 'Streamkit' in the Discord window."
    if any(k in low for k in ("pipe", "filenotfound", "no such file", "not running", "cannot find")):
        return "Discord isn't running. Open the Discord desktop app, then click Connect."
    return f"Couldn't connect to Discord: {msg[:160]}"
