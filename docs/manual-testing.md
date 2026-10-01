# Manual testing checklists

Audio capture, transcription, diarization, and the live web UI need real
hardware and aren't covered by CI. Run these by hand before tagging a release
or after touching the capture / orchestrator / speaker-registry code.

## Speech-to-text backend (Parakeet / faster-whisper)

1. `uv sync`, then `uv run python -c "import onnxruntime as o; print(o.__version__, o.get_available_providers())"`.
   Expect `1.24.x` and `CUDAExecutionProvider` in the list. If you see a
   1.26+ version or no CUDA provider, the CPU-only `onnxruntime` wheel is
   shadowing `onnxruntime-gpu`: `uv sync --reinstall-package onnxruntime-gpu`.
2. `sophist doctor` with `transcription.backend: parakeet`: a green line
   `transcription backend: parakeet (...) on CUDAExecutionProvider (...) — NVIDIA GeForce RTX 4090`,
   plus whether the weights are cached. With `backend: faster_whisper`:
   `... on CUDA (CTranslate2 ...) — <GPU name>`.
3. `sophist start` (parakeet). The console prints
   `Transcriber loaded (parakeet: nemo-parakeet-tdt-0.6b-v3, CUDAExecutionProvider on NVIDIA GeForce RTX 4090)`.
   First run downloads ~2.5 GB; later starts load in ~5 s. The log must NOT
   contain `Failed to create CUDAExecutionProvider` / `cudnn64_9.dll ... missing`;
   if it did, startup should have stopped with a RuntimeError naming the fix
   (there is no CPU fallback).
4. Play a podcast / call through the speakers. Utterances arrive with
   punctuation and capitalization; the dev console "transcribe" stage shows
   backend/model/provider/device, and p50 latency well under 200 ms per chunk.
5. Numbers, money and versions come through as digits ("$4.2 million",
   "version 1.30", "3:30"), not split at the decimal point.
6. Switch to `backend: faster_whisper`, restart, repeat step 4: same behavior
   as before this backend existed (whisper output, whisper latency).
7. Re-benchmark after changing models or onnxruntime:
   `uv run python scripts/stt_eval/build_eval_set.py` then
   `uv run python scripts/stt_eval/bench_stt.py`; update `docs/stt-eval.md`.
   Close other GPU-heavy apps first; timings are sensitive to contention.

## Mic + loopback parallel capture

1. `sophist list-devices` — confirm two tables render (loopback + input).
   Your microphone should appear under the Input table.
2. With `mic_device_index: null` in `config.yaml` and the UI mic dropdown
   left on "None — no mic capture": start capture, play audio through your
   speakers. Behaves exactly like the pre-mic build — loopback utterances
   appear with `Speaker_A` / `Speaker_B` etc.
3. Pick a mic in the UI dropdown (or set `mic_device_index` in config). Mute
   your speakers. Speak into the mic. Utterances appear labeled "You" with
   the mic visual accent (left-edge stripe).
4. Speakers + mic together: play a YouTube video AND speak into the mic.
   Both streams produce utterances; turns flush on speaker change.
5. Sidetone / echo test: enable Windows sidetone (Sound Control Panel → mic
   → Listen to this device). Speak. After 1–2 mic chunks have seeded the
   user centroid, the loopback echo of your voice should be attributed to
   `Speaker_USER` ("You"), not a new `Speaker_B`. If it consistently spawns
   a phantom speaker, lower `embedding_threshold` in `config.yaml` to 0.55
   and retry.
6. Unplug the mic mid-session. Loopback keeps running; an `error` event
   surfaces in the dev console with `source: "mic_capture"`.
7. Stop capture, restart. Confirm `Speaker_USER` is reset and re-renamed
   to "You" on the first mic chunk (no leakage from previous session).
8. Legacy config: an old `config.yaml` with only `device_index: 5` set
   (no `loopback_device_index`) still works, with one deprecation warning
   in the logs.
9. Rename "You" via the dev console speakers tab. Confirm the new name
   appears on subsequent mic cards and survives until session end.

## Listen to one app

1. `sophist list-devices` shows an "Apps playing audio" table with
   Discord marked as playing while you're in a call.
2. Join a Discord call and play a YouTube video in a browser at the same
   time. Set Call audio to "Discord · playing" and press Start.
   Expect: call lines in the transcript, nothing from the video.
3. Quit Discord fully (tray → Quit), reopen it, rejoin the call.
   Expect: the transcript picks back up within a few seconds, no restart.
4. Stop. Quit Discord. Press Start with Call audio still on Discord.
   Expect: "Discord isn't running. Open it, or pick Everything you hear."
5. End sophist.exe from Task Manager while listening. Expect: no
   sophist-capture.exe left in Task Manager.
6. On Windows 10 older than build 20348 (a VM is fine): the "Just one
   app" group is missing, Settings → Audio says one-app capture needs
   Windows 11, and a saved app choice starts on everything with an
   `error` event (`source: "app_capture"`).

## Diarization (pyannote community-1 / 3.1)

Needs a Hugging Face token (`uv run sophist keys set HF_TOKEN`, or
Settings → Keys) and the gated model terms accepted (see the
`diarization:` block in `config/config.example.yaml`). Offline regression
numbers on synthetic audio live in `docs/diar-eval.md`; this checklist is
the real-call check.

1. **Doctor.** `uv run sophist doctor` shows
   `diarization pipeline: pyannote/speaker-diarization-community-1 · device: cuda:0 (…)`,
   `pyannote.audio 4.x (telemetry disabled)` and a green
   `Hugging Face access:` line per required repo. Not-yet-accepted terms
   show a red line with the exact page to open.
2. **Gated error at start.** With a token whose account has NOT accepted
   community-1, `uv run sophist start` stops with one message naming
   `https://huggingface.co/pyannote/speaker-diarization-community-1` and the
   `diarization.pipeline: pyannote/speaker-diarization-3.1` fallback. No
   traceback wall.
3. **Load lines.** A normal start prints
   `Diarizer loaded (pyannote/speaker-diarization-community-1, cuda, exclusive output)`
   and `Speaker embedder loaded (shared:…)`. `standalone:` there means the
   pipeline didn't expose its embedding model and a second model was
   loaded; report it.
4. **No FFmpeg needed.** On a machine without FFmpeg on PATH, start and
   run a session. No torchcodec warning is printed and diarization works
   (audio is passed to pyannote in memory).
5. **3-speaker call, phantom speakers.** Play a recorded (or live)
   Teams/Meet call with exactly 3 people for ≥ 5 minutes, WASAPI loopback,
   Discord RPC off. Dev console Speakers tab: count `Speaker_X` labels.
   Repeat with `diarization.pipeline: pyannote/speaker-diarization-3.1`.
   community-1 must show no more labels than 3.1 did. Screenshot both.
6. **Backchannels.** In the same call, short "yeah"/"right" from a listener
   while someone talks must not create a new label, and must not steal the
   long speaker's card text (exclusive output gives each moment to one
   speaker).
7. **Latency.** Dev console Pipeline tab: `diarize` p50 should stay well
   under 150 ms for 3–10 s chunks on a 4090.
8. **Switch back.** Set `pipeline: pyannote/speaker-diarization-3.1`,
   restart, confirm it loads without community-1 access.

## Streaming partials (`transcription.partials`)

Background and pending numbers: `docs/realtime-speech.md`. Don't test on a
machine where someone is on a call.

1. With `partials: false` (default), capture runs exactly as before: no
   `transcript.partial` events in the dev console Events tab.
2. Set `partials: true`, restart. The console prints `Streaming partials on`.
   Play speech. `transcript.partial` events arrive about every 600 ms while
   someone talks, then the `transcript.utterance`, then a partial with empty
   `text` for that stream.
3. Final utterance latency (dev console Pipeline tab, `transcribe`) stays about
   where it was with partials off.
4. Start a brain round (talk for ~25 words with Ollama local): partials pause
   while the round is in flight (fewer events), then resume.
5. Plays and topic catch-up quotes never contain words that only appeared in
   a partial.

## Streaming Sortformer (`diarization.backend: sortformer`)

1. Set `backend: sortformer` with no runtime installed. `uv run sophist doctor`
   prints a red `NeMo-Speech.cpp runtime not found` line, numbered setup
   steps with the release URL and SHA-256, and the pyannote fallback.
   `sophist start` stops with the same steps (no traceback wall).
2. Install the runtime per those steps. Doctor shows
   `NeMo-Speech.cpp 0.1.0: …\nemo_speech_asr_c.dll` and the model status.
3. `sophist start` prints
   `Diarizer loaded (streaming sortformer 4spk-v2 (low), NeMo-Speech.cpp on cuda, max 4 speakers)`
   and no `Speaker embedder loaded` line.
4. A 3-person Teams/Meet call: labels are `Speaker_A..C` in order of first
   speech, stable for the whole call, backchannels attributed correctly.
   Mic utterances still say "You".
5. Rename and merge in the Speakers tab work; after merging B into A, new
   lines from that voice show A's name.
6. A 5-person call: when the 4th label appears, one `error` event warns about
   the 4-speaker cap and suggests `backend: pyannote`.

## Hangout view (recap, transcript, callouts, presence)

Most of this runs without hardware: open
`http://localhost:8765/?demo=1&join=1` (scripted call, loops; add
`&discord=1` for scripted Discord presence) or serve `web/static` with
`uv run python -m http.server 8771 --directory web/static`. Logic tests:
`node --test "web/tests/*.test.js"`. Then repeat 7-10 on a real call,
**never while the user is on a call they care about** (GPU load).

1. **Recap.** "Mode · N min · updated …", a serif topic, up to three
   bullets with real names (never "Speaker A"), and "Still open · …" only
   when the topic carries an open question. Hide recap survives a reload;
   under 700 px tall it starts collapsed. The mode name opens the mode
   popover.
2. **Transcript.** Names in a right-aligned column in each speaker's
   color with HH:MM under them; a continuing turn hides the name; filler
   lines ("mm-hmm", "yeah") are small and gray. Opening mid-call shows one
   "You joined at HH:MM" separator after the last line you missed; "Join
   mid-call" twice still shows exactly one.
3. **Live words.** Gray text with a clay caret at the end of the
   speaker's paragraph (name shows "talking"); the final line replaces it
   in place with no jump. A different speaker's words get their own
   pending turn. Stop clears any gray text. The newest line sits well
   above the composer.
4. **Reading back.** Scroll up while the call runs: the line under your
   eyes does not move for 30 s; "N new · Live" appears and returns you to
   the end. After two minutes off the end (or with the tab hidden), a
   "You missed N minutes" row offers Catch up.
5. **Callouts.** Short facts are dotted terms: tap for the gloss, tap
   again to hide; More opens the detail under it. Longer facts are gray
   one-line rows that expand in place. "Ask Name" / "Try this" / "Push
   back" cards read as a line in quotes you could say, with a one-line
   why under it: only the newest is open, older ones fold to one line
   (tap to reopen); Copy, Riff (a second phrasing threads under the
   card), Another, Ask and Dismiss (with Undo) work. Reminders read as a
   sentence with an "at HH:MM" link that flashes the earlier line. A
   catch-up shows as a sunk row with Read, which expands in place.
6. **Detail, keyboard, phone.** Ask opens the detail in place (quote,
   sources, follow-up box; Esc closes it). With nothing focused, `j`/`k` move through
   callouts and terms, `/` focuses the box, `c` and `r` press Catch me up
   and Help me chime in. At 375 px: no horizontal scroll, the composer
   wraps its buttons under the input. Settings → Display switches
   System / Light / Dark instantly and survives a reload.
7. **Presence (Discord call).** Avatars for the channel, the speaker
   gets the clay ring and moves first, "+N listening" for the rest; a new
   speaker's pending turn shows their name, not "…". The Discord chip
   only shows when it needs attention.
8. **Live brain.** Within ~15 s of real talk the recap fills; a question
   nobody answered shows under "Still open".
9. **Snappiness.** In a visible window, DevTools Performance for 20 s of
   live talk: no transcript frame over 16 ms, no layout shift on existing
   lines when a final replaces live words.
10. **Reconnect.** Kill and restart `sophist start` mid-call with the tab
    open: transcript, recap and pins come back; no stray live text.

## Discord bot (server-side) integration

Requires a real Discord bot — set up per the comment block in
`config/config.example.yaml` under `discord_bot:`. Set `enabled: true`,
populate `token` + `guild_id`, optionally `results_text_channel_id`.

1. **Bot online.** `uv run sophist start`. CLI prints
   `✓ Discord bot online (guild_id=…)`. The bot's user shows as Online in
   the Discord member list. `/sophist *` commands appear when you start
   typing `/` in any text channel of the configured guild.
2. **Disclosure on join.** From Discord: `/sophist join`. Bot enters the
   voice channel; the consent disclosure message appears either in the
   slash-command reply or in `disclosure_text_channel_id` if you set
   one. ToS-required — verify the wording reads as actually telling
   participants they're being recorded.
3. **Two-speaker isolation.** Get a second person into the channel.
   `/sophist start`. Both speak overlapping. Two utterance cards land in
   the Sophist web UI within a few seconds, each correctly attributed
   to its Discord display name — no diarization confusion, no
   `Speaker_X` placeholders.
4. **Mute mid-session.** Mute yourself in Discord. Utterances cease for
   that user but the other keeps producing cards. Unmute → resumes.
5. **Stop ≠ leave.** `/sophist stop`. Web UI stops getting cards. Bot
   stays in the voice channel (audible to participants). `/sophist start`
   resumes.
6. **Post-results toggle.** `/sophist post-results on` (or web UI toggle).
   Subsequent analysis results land as embeds in
   `results_text_channel_id`. Verify the throttle: a burst of analyses
   shouldn't flood the channel. Verify the headline picks the
   highest-confidence fallacy.
7. **RPC override.** With both `discord.enabled` (RPC) and
   `discord_bot.enabled` on: enter bot mode → RPC pill shows
   `off` while bot is recording. Stop recording → RPC restored to its
   previous mode.
8. **Self-user labeling.** Set `discord_bot.self_user_id` to your own
   Discord ID. Speak. Your utterances label as `capture.mic_display_name`
   ("You" by default) instead of your Discord nickname.
9. **Kick the bot mid-session.** Right-click bot → Disconnect. Sophist
   surfaces an `error` event ("Bot was disconnected…"). Recording stops
   cleanly. Web UI shows the error pill. `/sophist join` re-joins
   without restarting Sophist.
10. **Token leak check.** `GET http://localhost:8765/api/config` —
    confirm `discord_bot.token` shows masked (`xyz***`). `grep` the
    dev-console Logs tab and the JSON log file for the literal token
    after a full session — should return zero hits.
11. **Config-level mode.** Set `capture.capture_source: "bot"` in
    config.yaml. Restart Sophist. Web UI Start button kicks into bot
    mode without any web-UI toggling (errors with "Bot is not in a
    voice channel" if `/sophist join` hasn't been run yet).
12. **Switching while running.** Try `POST /api/capture/source` while
    capture is active. Returns 400 with "Stop capture before switching".
