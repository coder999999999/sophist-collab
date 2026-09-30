# Listen to one app — design

Date: 2026-09-30
Status: approved in chat, building on `feat/app-capture`

## Problem

Sophist hears the call through WASAPI loopback of an output device, so it
hears everything that device plays. A YouTube video in another tab gets
transcribed as if someone in the call said it. Most people have one output
(a headset) and can't route Discord somewhere else. The Discord bot path
does isolate the call, but it needs a server owner to install a bot. That
isn't how Sophist gets used: one person runs it on their own desktop.

## Goal

The user picks which app Sophist listens to ("Just Discord") in the same
place they pick call audio today. Sophist then hears that app and nothing
else, on the one output they already have. "Everything you hear" stays
available and is what happens when per-app capture can't work.

## How it works

Windows (build 20348 and later; every Windows 11) can capture one process
tree's audio: `ActivateAudioInterfaceAsync` on
`VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK` with
`AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK` in
`PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE`. `pyaudiowpatch`
doesn't expose it, and doing the async COM activation from Python is
fragile, so a small native helper does the capture.

### The helper: `sophist-capture.exe`

One C++ file (`native/app_capture/app_capture.cpp`), built with MSVC by
`scripts/build_app_capture.ps1`, static CRT, no dependencies. The built exe
is committed at `src/sophist/capture/bin/sophist-capture.exe` so users
never need a compiler. CI rebuilds it to prove the source compiles.

Two commands:

- `sophist-capture.exe list` prints one JSON object and exits 0:
  `{"supported": true, "build": 26200, "apps": [{"pid": 1234, "exe": "Discord.exe", "active": true}]}`.
  It walks the audio sessions on every active output device and skips the
  system-sounds session. Each app is reported by its **root pid**: the
  top ancestor with the same exe name. Discord plays call audio from a
  child process, and capture includes the whole tree under the pid it is
  given. `active` is true when any of the app's sessions is playing now.
  `supported` is false below build 20348.
- `sophist-capture.exe capture --pid N` captures that process tree:
  - First line on stdout is a JSON header, e.g.
    `{"rate": 16000, "channels": 1, "format": "s16"}`. Everything after it
    is raw little-endian PCM in that format.
  - It asks for 16 kHz mono 16-bit first and falls back to 48 kHz stereo
    and 44.1 kHz stereo if Windows refuses. The header says which it got.
  - When the app is silent Windows may deliver no packets. The helper
    writes silence to fill any gap longer than 100 ms, so the stream stays
    real-time and the VAD closes open segments.
  - Exit codes: `0` target exited or stdout closed, `2` Windows too old,
    `3` no such process, `4` Windows refused the capture, `5` bad
    arguments, `6` anything else. A one-line reason goes to stderr.

### Python side

- `capture/app_capture.py`, `AppCapture`: same `frames()` shape as
  `WasapiCapture` (16 kHz mono float32 `AudioFrame`s), so the orchestrator,
  VAD and diarizer don't change.
  - `list_apps()` runs `list` and returns `AppList(supported, apps)`.
  - `start(exe)` resolves the exe name to a root pid, starts the helper
    with `CREATE_NO_WINDOW`, puts it in a Job Object with
    `KILL_ON_JOB_CLOSE` (so it dies with Sophist), and waits up to 5 s for
    the header. Failures become `AppCaptureError` with a message the user
    can act on.
  - If the target app exits mid-call (Discord restarts or updates), the
    helper exits 0. `AppCapture` looks the exe up again every 2 s and
    reconnects, without ending the frame stream.
  - `stop()` kills the helper and ends `frames()`.
- `Context.capture_app` holds one `AppCapture`, built at startup when the
  helper exe exists.
- `CaptureOrchestrator.start(..., app=None)`: with an app it runs the
  loopback stream from `capture_app` instead of `capture_loopback`. The
  transcript `source` stays `"loopback"`, so everything downstream is the
  same.
  - Windows too old: publish an `error` event that says so and listen to
    everything instead. The user still gets a transcript.
  - App not running: fail the start with "Discord isn't running. Open it,
    or pick Everything you hear." Silently capturing YouTube is exactly
    what the user asked us not to do.
- `capture.state` gains `app` (exe name or null); `device_name` becomes the
  app's name ("Discord") while listening to one app.
- API: `GET /api/capture/apps` returns
  `{"supported": bool, "apps": [{"exe", "name", "pid", "active"}]}`.
  `POST /api/capture/start` accepts `app`.
- `sophist list-devices` also prints the apps.

### UI

The "Call audio" select (first-run card and Settings → Audio) gets a
"Just one app" group listing the apps from `/api/capture/apps`, above the
existing output devices. Values are `app:<exe>` or a device index.

- First run with no saved choice: pick Discord if it's in the list,
  otherwise "Everything you hear". Nobody has to know this exists for it
  to help.
- A saved app that isn't running still shows, as "Discord (not running)",
  so the choice stays visible.
- When `supported` is false the group is left out and the hint says
  "Listening to one app needs Windows 11."
- The app list refreshes whenever device lists load.

## Out of scope

- Excluding apps (the "everything except Chrome" mode). Easy to add later
  with `PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE`.
- Several apps at once.
- Code-signing the helper.
- Status events while waiting for a closed app to come back (logged only).

## Testing

- Pure logic under pytest: header parsing, PCM conversion, app-list
  parsing, exit-code messages.
- `AppCapture` end to end against a fake helper (a Python script that
  speaks the same protocol), covering the header wait, frames, error exits
  and reconnect.
- Orchestrator: app routing and both fallbacks, with fakes.
- API routes with fakes.
- UI option building and default choice in `web/static/js/logic/apps.js`
  under `node --test`.
- Real helper: `list` on this machine. A real capture run is manual (it
  needs something playing), with no audio written to disk.
