# Listen to One App Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the user pick one app (e.g. Discord) as Sophist's call audio, so other sounds on the same output (a YouTube tab) never reach the transcript.

**Architecture:** A small C++ helper (`sophist-capture.exe`) uses Windows process-loopback capture and streams PCM on stdout. `AppCapture` in Python runs it as a child process and exposes the same `frames()` stream as `WasapiCapture`, so the orchestrator swaps the source and nothing downstream changes. The UI adds a "Just one app" group to the existing "Call audio" select.

**Tech Stack:** C++17 / MSVC / WASAPI + WRL; Python 3.11 asyncio subprocess + ctypes (Job Object); FastAPI; vanilla JS with `node --test`.

**Spec:** `docs/superpowers/specs/2026-09-30-app-capture-design.md`

## Global Constraints

- Windows only. No platform detection (`platform.system()`, `sys.platform`). The Windows *build* check lives in the helper, not in Python.
- Per-app capture needs Windows build **20348** or later.
- The helper is committed at `src/sophist/capture/bin/sophist-capture.exe`, built from `native/app_capture/app_capture.cpp` by `scripts/build_app_capture.ps1`.
- Helper exit codes: `0` target exited / stdout closed, `2` Windows too old, `3` no such process, `4` Windows refused, `5` bad arguments, `6` anything else.
- Output of `AppCapture.frames()`: 16 kHz mono float32 `AudioFrame`s, ~20 ms each (same as `WasapiCapture`).
- Transcript `source` stays `"loopback"` for app capture.
- No call audio is ever written to disk, including in tests and manual checks.
- Errors are specific and actionable: say what's wrong and what to do.
- `from __future__ import annotations`, type hints, mypy strict, structlog.
- Run Python tests from the worktree with the main venv: `PYTHONPATH=src C:/Users/user1/Documents/source/sophist-collab/.venv/Scripts/python.exe -m pytest`. Run UI tests with `node --test "web/tests/*.test.js"`.

## Review Focus

1. **The app goes quiet for minutes.** Windows may deliver no packets at all; the stream must keep flowing as silence so VAD closes the open segment. Pinned by the real-helper silence test in Task 1.
2. **Discord restarts or updates mid-call.** The frame stream must survive and pick the new process up. Pinned by `test_reconnects_when_app_restarts` in Task 3.
3. **The chosen app isn't running when you press Start.** Start must fail with "Discord isn't running…", never silently fall back to everything. Pinned in Task 4 and Task 5.
4. **Sophist is killed hard (Task Manager, crash).** The helper must not keep running. Pinned by `test_job_object_kills_helper_when_closed` in Task 3.
5. **Exe name case differs** (`discord.exe` saved vs `Discord.exe` reported). Matching must be case-insensitive in Python and JS. Pinned in Task 2 and Task 6.

---

### Task 1: Native helper `sophist-capture.exe`

**Files:**
- Create: `native/app_capture/app_capture.cpp`
- Create: `scripts/build_app_capture.ps1`
- Create (built): `src/sophist/capture/bin/sophist-capture.exe`
- Modify: `.github/workflows/tests.yml` (add a build job)
- Test: `tests/test_app_capture_helper.py`

**Interfaces:**
- Produces: the CLI `sophist-capture.exe list` → one JSON line `{"supported": bool, "build": int, "apps": [{"pid": int, "exe": str, "active": bool}]}`; `sophist-capture.exe capture --pid N` → JSON header line `{"rate": int, "channels": int, "format": "s16"}` then raw s16le PCM; exit codes as in Global Constraints.

- [ ] **Step 1: Write the failing tests**

```python
"""The real sophist-capture.exe, run on this machine (Windows only).

These don't play or store any audio. The capture test targets the pytest
process itself, which plays nothing, so it only checks that the helper
keeps a real-time stream of silence flowing.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

HELPER = Path(__file__).resolve().parents[1] / "src" / "sophist" / "capture" / "bin" / "sophist-capture.exe"

pytestmark = pytest.mark.skipif(not HELPER.exists(), reason="helper not built")


def _run(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run([str(HELPER), *args], capture_output=True, timeout=20)


def test_list_prints_json() -> None:
    r = _run("list")
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert isinstance(data["supported"], bool)
    assert data["build"] > 0
    for app in data["apps"]:
        assert app["pid"] > 0
        assert app["exe"]
        assert isinstance(app["active"], bool)


def test_bad_args_exit_5() -> None:
    assert _run("nonsense").returncode == 5
    assert _run("capture", "--pid", "abc").returncode == 5


def test_missing_process_exit_3() -> None:
    supported = json.loads(_run("list").stdout)["supported"]
    r = _run("capture", "--pid", "4000000000")
    assert r.returncode == (3 if supported else 2)
    assert r.stderr.strip()


def test_silent_target_still_streams_real_time() -> None:
    if not json.loads(_run("list").stdout)["supported"]:
        pytest.skip("Windows build too old for per-app capture")
    proc = subprocess.Popen(
        [str(HELPER), "capture", "--pid", str(os.getpid())],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdout is not None
        header = json.loads(proc.stdout.readline())
        assert header["format"] == "s16"
        bytes_per_s = header["rate"] * header["channels"] * 2
        t0 = time.monotonic()
        got = 0
        while time.monotonic() - t0 < 1.5:
            got += len(proc.stdout.read1(65536))
        elapsed = time.monotonic() - t0
        # Silence padding keeps the stream within ~100 ms of real time.
        assert got >= bytes_per_s * (elapsed - 0.35)
    finally:
        proc.kill()
        proc.wait()
```

- [ ] **Step 2: Run the tests to verify they skip (helper not built yet)**

Run: `PYTHONPATH=src C:/Users/user1/Documents/source/sophist-collab/.venv/Scripts/python.exe -m pytest tests/test_app_capture_helper.py -v`
Expected: 4 skipped, "helper not built"

- [ ] **Step 3: Write the helper**

`native/app_capture/app_capture.cpp`:

```cpp
// sophist-capture.exe: capture one app's audio for Sophist.
//
//   sophist-capture.exe list
//   sophist-capture.exe capture --pid <pid>
//
// Protocol and exit codes: docs/superpowers/specs/2026-09-30-app-capture-design.md
// Build: scripts/build_app_capture.ps1

#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <audioclient.h>
#include <audioclientactivationparams.h>
#include <audiopolicy.h>
#include <mmdeviceapi.h>
#include <tlhelp32.h>
#include <wrl/client.h>
#include <wrl/implements.h>

#include <cstdarg>
#include <cstdio>
#include <cwchar>
#include <map>
#include <string>
#include <vector>

using Microsoft::WRL::ClassicCom;
using Microsoft::WRL::ComPtr;
using Microsoft::WRL::FtmBase;
using Microsoft::WRL::Make;
using Microsoft::WRL::RuntimeClass;
using Microsoft::WRL::RuntimeClassFlags;

enum ExitCode { kOk = 0, kUnsupported = 2, kNoProcess = 3, kRefused = 4, kBadArgs = 5, kFailed = 6 };

static const DWORD kMinBuild = 20348;
static HANDLE g_out = nullptr;

static int Fail(int code, const char* fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
    return code;
}

static bool WriteAll(const void* data, size_t size) {
    const BYTE* p = static_cast<const BYTE*>(data);
    while (size > 0) {
        DWORD n = 0;
        DWORD want = size > 0x100000 ? 0x100000 : static_cast<DWORD>(size);
        if (!WriteFile(g_out, p, want, &n, nullptr) || n == 0) return false;
        p += n;
        size -= n;
    }
    return true;
}

static DWORD WindowsBuild() {
    using RtlGetVersionFn = LONG(WINAPI*)(PRTL_OSVERSIONINFOW);
    HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    auto fn = ntdll ? reinterpret_cast<RtlGetVersionFn>(GetProcAddress(ntdll, "RtlGetVersion")) : nullptr;
    RTL_OSVERSIONINFOW info{};
    info.dwOSVersionInfoSize = sizeof(info);
    if (!fn || fn(&info) != 0) return 0;
    return info.dwBuildNumber;
}

static std::string Utf8(const std::wstring& w) {
    if (w.empty()) return {};
    int n = WideCharToMultiByte(CP_UTF8, 0, w.data(), static_cast<int>(w.size()), nullptr, 0, nullptr, nullptr);
    std::string s(n, '\0');
    WideCharToMultiByte(CP_UTF8, 0, w.data(), static_cast<int>(w.size()), s.data(), n, nullptr, nullptr);
    return s;
}

static std::string JsonString(const std::string& s) {
    std::string out = "\"";
    for (unsigned char c : s) {
        if (c == '"' || c == '\\') {
            out += '\\';
            out += static_cast<char>(c);
        } else if (c < 0x20) {
            char buf[8];
            snprintf(buf, sizeof buf, "\\u%04x", c);
            out += buf;
        } else {
            out += static_cast<char>(c);
        }
    }
    return out + "\"";
}

// ── list ────────────────────────────────────────────────────────────────

struct ProcInfo {
    DWORD parent = 0;
    std::wstring exe;
};

static std::map<DWORD, ProcInfo> ProcessTable() {
    std::map<DWORD, ProcInfo> table;
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (snap == INVALID_HANDLE_VALUE) return table;
    PROCESSENTRY32W e{};
    e.dwSize = sizeof(e);
    for (BOOL ok = Process32FirstW(snap, &e); ok; ok = Process32NextW(snap, &e)) {
        table[e.th32ProcessID] = ProcInfo{e.th32ParentProcessID, e.szExeFile};
    }
    CloseHandle(snap);
    return table;
}

// Discord (and browsers) play audio from a child process. Capture includes
// the whole tree under the pid it's given, so report the top ancestor with
// the same exe name.
static DWORD RootPid(const std::map<DWORD, ProcInfo>& table, DWORD pid) {
    for (int hops = 0; hops < 64; ++hops) {
        auto me = table.find(pid);
        if (me == table.end()) break;
        auto parent = table.find(me->second.parent);
        if (parent == table.end() || parent->first == pid ||
            _wcsicmp(parent->second.exe.c_str(), me->second.exe.c_str()) != 0) {
            break;
        }
        pid = parent->first;
    }
    return pid;
}

struct App {
    std::wstring exe;
    bool active = false;
};

static int List() {
    DWORD build = WindowsBuild();
    auto table = ProcessTable();
    std::map<DWORD, App> apps;  // keyed by root pid

    ComPtr<IMMDeviceEnumerator> enumerator;
    HRESULT hr = CoCreateInstance(__uuidof(MMDeviceEnumerator), nullptr, CLSCTX_ALL, IID_PPV_ARGS(&enumerator));
    if (FAILED(hr)) return Fail(kFailed, "Couldn't open the Windows audio device list (0x%08lx).", hr);

    ComPtr<IMMDeviceCollection> devices;
    UINT deviceCount = 0;
    if (SUCCEEDED(enumerator->EnumAudioEndpoints(eRender, DEVICE_STATE_ACTIVE, &devices))) {
        devices->GetCount(&deviceCount);
    }
    for (UINT d = 0; d < deviceCount; ++d) {
        ComPtr<IMMDevice> device;
        ComPtr<IAudioSessionManager2> manager;
        ComPtr<IAudioSessionEnumerator> sessions;
        if (FAILED(devices->Item(d, &device)) ||
            FAILED(device->Activate(__uuidof(IAudioSessionManager2), CLSCTX_ALL, nullptr,
                                    reinterpret_cast<void**>(manager.GetAddressOf()))) ||
            FAILED(manager->GetSessionEnumerator(&sessions))) {
            continue;
        }
        int count = 0;
        sessions->GetCount(&count);
        for (int i = 0; i < count; ++i) {
            ComPtr<IAudioSessionControl> control;
            ComPtr<IAudioSessionControl2> control2;
            if (FAILED(sessions->GetSession(i, &control)) || FAILED(control.As(&control2))) continue;
            if (control2->IsSystemSoundsSession() == S_OK) continue;
            DWORD pid = 0;
            if (FAILED(control2->GetProcessId(&pid)) || pid == 0) continue;
            if (table.find(pid) == table.end()) continue;
            AudioSessionState state = AudioSessionStateInactive;
            control->GetState(&state);
            DWORD root = RootPid(table, pid);
            App& app = apps[root];
            app.exe = table[root].exe;
            app.active = app.active || state == AudioSessionStateActive;
        }
    }

    std::string out = "{\"supported\": ";
    out += build >= kMinBuild ? "true" : "false";
    out += ", \"build\": " + std::to_string(build) + ", \"apps\": [";
    bool first = true;
    for (const auto& [pid, app] : apps) {
        if (!first) out += ", ";
        first = false;
        out += "{\"pid\": " + std::to_string(pid) + ", \"exe\": " + JsonString(Utf8(app.exe)) +
               ", \"active\": " + (app.active ? "true" : "false") + "}";
    }
    out += "]}\n";
    return WriteAll(out.data(), out.size()) ? kOk : kFailed;
}

// ── capture ─────────────────────────────────────────────────────────────

class ActivationHandler
    : public RuntimeClass<RuntimeClassFlags<ClassicCom>, FtmBase, IActivateAudioInterfaceCompletionHandler> {
public:
    HANDLE done = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    HRESULT result = E_FAIL;
    ComPtr<IAudioClient> client;

    ~ActivationHandler() override { CloseHandle(done); }

    STDMETHOD(ActivateCompleted)(IActivateAudioInterfaceAsyncOperation* op) override {
        HRESULT activateHr = E_FAIL;
        ComPtr<IUnknown> unk;
        HRESULT hr = op->GetActivateResult(&activateHr, &unk);
        result = FAILED(hr) ? hr : activateHr;
        if (SUCCEEDED(result)) result = unk.As(&client);
        SetEvent(done);
        return S_OK;
    }
};

static HRESULT ActivateProcessLoopback(DWORD pid, ComPtr<IAudioClient>& client) {
    AUDIOCLIENT_ACTIVATION_PARAMS params{};
    params.ActivationType = AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK;
    params.ProcessLoopbackParams.TargetProcessId = pid;
    params.ProcessLoopbackParams.ProcessLoopbackMode = PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE;
    PROPVARIANT pv{};
    pv.vt = VT_BLOB;
    pv.blob.cbSize = sizeof(params);
    pv.blob.pBlobData = reinterpret_cast<BYTE*>(&params);

    auto handler = Make<ActivationHandler>();
    ComPtr<IActivateAudioInterfaceAsyncOperation> op;
    HRESULT hr = ActivateAudioInterfaceAsync(VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK, __uuidof(IAudioClient), &pv,
                                             handler.Get(), &op);
    if (FAILED(hr)) return hr;
    if (WaitForSingleObject(handler->done, 10000) != WAIT_OBJECT_0) return HRESULT_FROM_WIN32(ERROR_TIMEOUT);
    if (FAILED(handler->result)) return handler->result;
    client = handler->client;
    return S_OK;
}

struct Format {
    DWORD rate;
    WORD channels;
};

// 16 kHz mono is what Sophist wants; the others are fallbacks in case
// Windows won't convert. The header tells Python which one it got.
static const Format kFormats[] = {{16000, 1}, {48000, 2}, {44100, 2}};

static int Capture(DWORD pid) {
    DWORD build = WindowsBuild();
    if (build < kMinBuild) {
        return Fail(kUnsupported, "Listening to one app needs Windows 11 or Windows 10 build %lu+. This PC is build %lu.",
                    kMinBuild, build);
    }
    HANDLE target = OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (!target) return Fail(kNoProcess, "No running process with id %lu.", pid);

    ComPtr<IAudioClient> client;
    Format got{};
    HRESULT hr = E_FAIL;
    const DWORD flagSets[] = {
        AUDCLNT_STREAMFLAGS_LOOPBACK | AUDCLNT_STREAMFLAGS_EVENTCALLBACK | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM,
        AUDCLNT_STREAMFLAGS_LOOPBACK | AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
    };
    for (const Format& f : kFormats) {
        for (DWORD flags : flagSets) {
            ComPtr<IAudioClient> candidate;
            hr = ActivateProcessLoopback(pid, candidate);
            if (FAILED(hr)) continue;
            WAVEFORMATEX fmt{};
            fmt.wFormatTag = WAVE_FORMAT_PCM;
            fmt.nChannels = f.channels;
            fmt.nSamplesPerSec = f.rate;
            fmt.wBitsPerSample = 16;
            fmt.nBlockAlign = static_cast<WORD>(f.channels * 2);
            fmt.nAvgBytesPerSec = f.rate * fmt.nBlockAlign;
            hr = candidate->Initialize(AUDCLNT_SHAREMODE_SHARED, flags, 2000000, 0, &fmt, nullptr);
            if (SUCCEEDED(hr)) {
                client = candidate;
                got = f;
                break;
            }
        }
        if (client) break;
    }
    if (!client) return Fail(kRefused, "Windows refused to capture process %lu (0x%08lx).", pid, hr);

    HANDLE ready = CreateEventW(nullptr, FALSE, FALSE, nullptr);
    ComPtr<IAudioCaptureClient> capture;
    if (FAILED(hr = client->SetEventHandle(ready)) || FAILED(hr = client->GetService(IID_PPV_ARGS(&capture))) ||
        FAILED(hr = client->Start())) {
        return Fail(kRefused, "Couldn't start capturing process %lu (0x%08lx).", pid, hr);
    }

    char header[128];
    int n = snprintf(header, sizeof header, "{\"rate\": %lu, \"channels\": %u, \"format\": \"s16\"}\n", got.rate,
                     static_cast<unsigned>(got.channels));
    if (!WriteAll(header, static_cast<size_t>(n))) return kOk;

    const size_t frameBytes = static_cast<size_t>(got.channels) * 2;
    LARGE_INTEGER freq, t0;
    QueryPerformanceFrequency(&freq);
    QueryPerformanceCounter(&t0);
    unsigned long long written = 0;  // frames
    std::vector<BYTE> zeros;
    HANDLE waits[2] = {ready, target};

    for (;;) {
        DWORD w = WaitForMultipleObjects(2, waits, FALSE, 50);
        if (w == WAIT_OBJECT_0 + 1) {
            fprintf(stderr, "Process %lu exited.\n", pid);
            break;
        }
        if (w == WAIT_FAILED) return Fail(kFailed, "Waiting for audio failed (%lu).", GetLastError());

        bool gotPacket = false;
        UINT32 packet = 0;
        while (SUCCEEDED(hr = capture->GetNextPacketSize(&packet)) && packet > 0) {
            BYTE* data = nullptr;
            UINT32 frames = 0;
            DWORD flags = 0;
            if (FAILED(hr = capture->GetBuffer(&data, &frames, &flags, nullptr, nullptr))) break;
            size_t bytes = frames * frameBytes;
            bool ok;
            if (flags & AUDCLNT_BUFFERFLAGS_SILENT) {
                zeros.assign(bytes, 0);
                ok = WriteAll(zeros.data(), bytes);
            } else {
                ok = WriteAll(data, bytes);
            }
            capture->ReleaseBuffer(frames);
            if (!ok) return kOk;  // Sophist closed the pipe
            written += frames;
            gotPacket = true;
        }
        if (FAILED(hr)) return Fail(kFailed, "Capture stopped (0x%08lx).", hr);

        // A silent app may deliver nothing at all. Fill gaps over 100 ms
        // with silence so the stream stays real-time and VAD can close
        // the open segment.
        if (!gotPacket) {
            LARGE_INTEGER now;
            QueryPerformanceCounter(&now);
            auto expected = static_cast<unsigned long long>(
                static_cast<double>(now.QuadPart - t0.QuadPart) * got.rate / static_cast<double>(freq.QuadPart));
            if (expected > written + got.rate / 10) {
                size_t bytes = static_cast<size_t>(expected - written) * frameBytes;
                zeros.assign(bytes, 0);
                if (!WriteAll(zeros.data(), bytes)) return kOk;
                written = expected;
            }
        }
    }
    client->Stop();
    return kOk;
}

int wmain(int argc, wchar_t** argv) {
    g_out = GetStdHandle(STD_OUTPUT_HANDLE);
    if (FAILED(CoInitializeEx(nullptr, COINIT_MULTITHREADED))) return Fail(kFailed, "COM init failed.");
    if (argc == 2 && wcscmp(argv[1], L"list") == 0) return List();
    if (argc == 4 && wcscmp(argv[1], L"capture") == 0 && wcscmp(argv[2], L"--pid") == 0) {
        wchar_t* end = nullptr;
        unsigned long pid = wcstoul(argv[3], &end, 10);
        if (end != argv[3] && *end == L'\0' && pid > 0) return Capture(pid);
    }
    return Fail(kBadArgs, "usage: sophist-capture.exe list | capture --pid <pid>");
}
```

`scripts/build_app_capture.ps1`:

```powershell
# Builds src/sophist/capture/bin/sophist-capture.exe from
# native/app_capture/app_capture.cpp. Needs Visual Studio 2022 or its Build
# Tools with the "Desktop development with C++" workload.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
if (-not (Test-Path $vswhere)) {
    throw "vswhere.exe not found. Install Visual Studio 2022 Build Tools with the 'Desktop development with C++' workload."
}
$vs = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $vs) { throw "No Visual Studio with C++ tools found. Install the 'Desktop development with C++' workload." }
$vcvars = Join-Path $vs "VC\Auxiliary\Build\vcvars64.bat"
$src = Join-Path $root "native\app_capture\app_capture.cpp"
$outDir = Join-Path $root "src\sophist\capture\bin"
$objDir = Join-Path $env:TEMP "sophist-capture-build"
New-Item -ItemType Directory -Force $outDir, $objDir | Out-Null
$out = Join-Path $outDir "sophist-capture.exe"
$cl = "cl /nologo /std:c++17 /O2 /MT /EHsc /W4 /DUNICODE /D_UNICODE /Brepro " +
      "/Fo`"$objDir\\`" /Fe`"$out`" `"$src`" ole32.lib mmdevapi.lib /link /Brepro"
cmd /c "`"$vcvars`" >nul && $cl"
if ($LASTEXITCODE -ne 0) { throw "Build failed (exit $LASTEXITCODE)." }
Write-Host "Built $out"
```

- [ ] **Step 4: Build and run the tests**

Run: `powershell -ExecutionPolicy Bypass -File scripts/build_app_capture.ps1`
Expected: `Built ...\sophist-capture.exe`, no warnings.

Run: `PYTHONPATH=src C:/Users/user1/Documents/source/sophist-collab/.venv/Scripts/python.exe -m pytest tests/test_app_capture_helper.py -v`
Expected: 4 passed.

Also run `src/sophist/capture/bin/sophist-capture.exe list` and check that apps playing audio right now show up (e.g. Discord.exe, chrome.exe).

- [ ] **Step 5: Add the CI build job**

Append to `.github/workflows/tests.yml` under `jobs:`:

```yaml
  app-capture-helper:
    # Proves native/app_capture/app_capture.cpp still compiles. The committed
    # exe in src/sophist/capture/bin/ is what users run.
    runs-on: windows-latest
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262  # v4

      - name: Build sophist-capture.exe
        run: powershell -ExecutionPolicy Bypass -File scripts/build_app_capture.ps1

      - name: Smoke test
        run: src/sophist/capture/bin/sophist-capture.exe list
```

- [ ] **Step 6: Commit**

```bash
git add native/app_capture/app_capture.cpp scripts/build_app_capture.ps1 src/sophist/capture/bin/sophist-capture.exe tests/test_app_capture_helper.py .github/workflows/tests.yml
git commit -m "feat(capture): add sophist-capture.exe for per-app loopback"
```

---

### Task 2: Protocol parsing and PCM conversion

**Files:**
- Create: `src/sophist/capture/app_capture.py` (pure parts only in this task)
- Test: `tests/test_app_capture.py`

**Interfaces:**
- Produces:
  - `HELPER_PATH: Path`, `EXIT_TARGET_GONE = 0`, `EXIT_UNSUPPORTED = 2`, `EXIT_NO_PROCESS = 3`, `EXIT_REFUSED = 4`
  - `class AppCaptureError(RuntimeError)`, `class AppCaptureUnsupported(AppCaptureError)`
  - `@dataclass StreamFormat(rate: int, channels: int)` with `frame_bytes: int`
  - `@dataclass AudioApp(pid: int, exe: str, active: bool)` with `name: str`
  - `@dataclass AppList(supported: bool, apps: list[AudioApp])` with `find(exe: str) -> AudioApp | None`
  - `app_display_name(exe: str) -> str`
  - `parse_app_list(raw: str | bytes) -> AppList`
  - `parse_header(line: bytes) -> StreamFormat`
  - `pcm_to_mono_f32(pcm: bytes, fmt: StreamFormat, target_rate: int) -> np.ndarray`
  - `exit_message(code: int, exe: str, stderr: str) -> str`

- [ ] **Step 1: Write the failing tests**

```python
"""AppCapture: protocol parsing, conversion, and the subprocess lifecycle."""

from __future__ import annotations

import json

import numpy as np
import pytest

from sophist.capture.app_capture import (
    AppCaptureError,
    AppList,
    AudioApp,
    StreamFormat,
    app_display_name,
    exit_message,
    parse_app_list,
    parse_header,
    pcm_to_mono_f32,
)


def test_parse_app_list_sorts_playing_first() -> None:
    raw = json.dumps({"supported": True, "build": 26200, "apps": [
        {"pid": 5, "exe": "chrome.exe", "active": False},
        {"pid": 9, "exe": "Discord.exe", "active": True},
    ]})
    apps = parse_app_list(raw)
    assert apps.supported is True
    assert [a.exe for a in apps.apps] == ["Discord.exe", "chrome.exe"]
    assert apps.apps[0].name == "Discord"


def test_find_is_case_insensitive_and_prefers_playing() -> None:
    apps = AppList(True, [
        AudioApp(pid=1, exe="Discord.exe", active=False),
        AudioApp(pid=2, exe="Discord.exe", active=True),
    ])
    found = apps.find("discord.EXE")
    assert found is not None and found.pid == 2
    assert apps.find("zoom.exe") is None


def test_display_name() -> None:
    assert app_display_name("Discord.exe") == "Discord"
    assert app_display_name("thing") == "thing"
    assert app_display_name(".exe") == ".exe"


def test_parse_header() -> None:
    fmt = parse_header(b'{"rate": 48000, "channels": 2, "format": "s16"}\n')
    assert fmt == StreamFormat(48000, 2)
    assert fmt.frame_bytes == 4


@pytest.mark.parametrize("line", [b"garbage\n", b"[]\n", b'{"rate": 0, "channels": 1, "format": "s16"}\n',
                                  b'{"rate": 16000, "channels": 1, "format": "f32"}\n'])
def test_bad_header_raises(line: bytes) -> None:
    with pytest.raises(AppCaptureError, match="unreadable header"):
        parse_header(line)


def test_pcm_mono_16k_passthrough() -> None:
    pcm = np.array([0, 16384, -32768], dtype="<i2").tobytes()
    out = pcm_to_mono_f32(pcm, StreamFormat(16000, 1), 16000)
    assert out.dtype == np.float32
    np.testing.assert_allclose(out, [0.0, 0.5, -1.0])


def test_pcm_stereo_48k_downmixes_and_resamples() -> None:
    frames = 960  # 20 ms at 48 kHz
    left = np.full(frames, 16384, dtype="<i2")
    right = np.zeros(frames, dtype="<i2")
    pcm = np.column_stack([left, right]).astype("<i2").tobytes()
    out = pcm_to_mono_f32(pcm, StreamFormat(48000, 2), 16000)
    assert len(out) == 320
    assert out.dtype == np.float32
    assert abs(float(np.median(out)) - 0.25) < 0.01


def test_exit_messages_are_actionable() -> None:
    assert "Windows 11" in exit_message(2, "Discord.exe", "")
    assert exit_message(3, "Discord.exe", "") == "Discord isn't running. Open it, or pick Everything you hear."
    assert "wouldn't let Sophist listen to Discord" in exit_message(4, "Discord.exe", "0x80070005")
    assert "exit 6" in exit_message(6, "Discord.exe", "boom")
```

- [ ] **Step 2: Run to verify failure**

Run: `PYTHONPATH=src C:/Users/user1/Documents/source/sophist-collab/.venv/Scripts/python.exe -m pytest tests/test_app_capture.py -v`
Expected: FAIL, `ModuleNotFoundError: No module named 'sophist.capture.app_capture'`

- [ ] **Step 3: Implement**

`src/sophist/capture/app_capture.py`:

```python
"""Capture one app's audio through sophist-capture.exe.

Windows can loop back a single process tree's audio (build 20348+, every
Windows 11). The COM activation for that is async and fragile from Python,
so a small native helper does the capture and streams PCM on stdout.
Protocol: docs/superpowers/specs/2026-09-30-app-capture-design.md.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import structlog
from scipy.signal import resample_poly

logger = structlog.get_logger(__name__)

HELPER_PATH = Path(__file__).parent / "bin" / "sophist-capture.exe"

EXIT_TARGET_GONE = 0
EXIT_UNSUPPORTED = 2
EXIT_NO_PROCESS = 3
EXIT_REFUSED = 4


class AppCaptureError(RuntimeError):
    """Listening to one app failed. The message is written for the user."""


class AppCaptureUnsupported(AppCaptureError):
    """This Windows build can't capture a single app."""


@dataclass(frozen=True, slots=True)
class StreamFormat:
    rate: int
    channels: int

    @property
    def frame_bytes(self) -> int:
        return 2 * self.channels  # s16


@dataclass(frozen=True, slots=True)
class AudioApp:
    pid: int
    exe: str
    active: bool

    @property
    def name(self) -> str:
        return app_display_name(self.exe)


@dataclass(frozen=True, slots=True)
class AppList:
    supported: bool
    apps: list[AudioApp]

    def find(self, exe: str) -> AudioApp | None:
        """The app with this exe name, ignoring case. A playing one wins."""
        matches = [a for a in self.apps if a.exe.lower() == exe.lower()]
        matches.sort(key=lambda a: not a.active)
        return matches[0] if matches else None


def app_display_name(exe: str) -> str:
    stem = exe[:-4] if exe.lower().endswith(".exe") else exe
    return stem or exe


def parse_app_list(raw: str | bytes) -> AppList:
    data = json.loads(raw)
    apps = [
        AudioApp(pid=int(a["pid"]), exe=str(a["exe"]), active=bool(a["active"]))
        for a in data.get("apps", [])
    ]
    apps.sort(key=lambda a: (not a.active, a.exe.lower()))
    return AppList(supported=bool(data.get("supported")), apps=apps)


def parse_header(line: bytes) -> StreamFormat:
    try:
        data = json.loads(line)
        fmt = StreamFormat(rate=int(data["rate"]), channels=int(data["channels"]))
        if data.get("format") != "s16" or fmt.rate <= 0 or fmt.channels <= 0:
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise AppCaptureError(
            f"sophist-capture.exe sent an unreadable header: {line[:200]!r}"
        ) from None
    return fmt


def pcm_to_mono_f32(pcm: bytes, fmt: StreamFormat, target_rate: int) -> np.ndarray:
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    if fmt.channels > 1:
        samples = samples.reshape(-1, fmt.channels).mean(axis=1)
    if fmt.rate != target_rate:
        g = math.gcd(fmt.rate, target_rate)
        samples = resample_poly(samples, target_rate // g, fmt.rate // g)
    return np.asarray(samples, dtype=np.float32)


def exit_message(code: int, exe: str, stderr: str) -> str:
    name = app_display_name(exe)
    if code == EXIT_UNSUPPORTED:
        return "Listening to one app needs Windows 11 (or Windows 10 build 20348 or later)."
    if code in (EXIT_NO_PROCESS, EXIT_TARGET_GONE):
        return f"{name} isn't running. Open it, or pick Everything you hear."
    if code == EXIT_REFUSED:
        return f"Windows wouldn't let Sophist listen to {name}. {stderr}".strip()
    return f"sophist-capture.exe stopped (exit {code}). {stderr}".strip()
```

- [ ] **Step 4: Run tests**

Run: `PYTHONPATH=src C:/Users/user1/Documents/source/sophist-collab/.venv/Scripts/python.exe -m pytest tests/test_app_capture.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add src/sophist/capture/app_capture.py tests/test_app_capture.py
git commit -m "feat(capture): parse the app-capture helper protocol"
```

---

### Task 3: `AppCapture` subprocess lifecycle

**Files:**
- Modify: `src/sophist/capture/app_capture.py`
- Modify: `src/sophist/capture/base.py` (add `FrameSource` protocol)
- Create: `tests/fake_capture_helper.py`
- Test: `tests/test_app_capture.py` (append)

**Interfaces:**
- Consumes: everything from Task 2.
- Produces:
  - `class FrameSource(Protocol)` in `capture/base.py`: `def frames(self) -> AsyncIterator[AudioFrame]`
  - `class AppCapture` with `__init__(sample_rate: int = 16000, helper: Sequence[str] | None = None, header_timeout: float = 5.0, reconnect_s: float = 2.0)`, `async list_apps() -> AppList`, `async start(exe: str) -> AudioApp`, `async stop() -> None`, `frames() -> AsyncIterator[AudioFrame]`
  - `helper_available() -> bool`

- [ ] **Step 1: Write the fake helper**

`tests/fake_capture_helper.py`:

```python
"""Stand-in for sophist-capture.exe in tests: same CLI, same stdout protocol.

    python fake_capture_helper.py <script.json> list
    python fake_capture_helper.py <script.json> capture --pid N

script.json:
    {"list": <what `list` prints>,
     "captures": [{"header": {...} | null, "chunks": 5, "exit": 0,
                   "stderr": "", "hang": false}, ...]}

Each capture run takes the next entry (the last one repeats) and appends
its --pid to <script>.pids.
"""

from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path


def main() -> int:
    script = Path(sys.argv[1])
    cmd = sys.argv[2:]
    cfg = json.loads(script.read_text())
    if cmd == ["list"]:
        sys.stdout.write(json.dumps(cfg["list"]) + "\n")
        return 0
    pid = cmd[2]
    counter = script.with_suffix(".count")
    n = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(n + 1))
    with script.with_suffix(".pids").open("a") as f:
        f.write(pid + "\n")
    run = cfg["captures"][min(n, len(cfg["captures"]) - 1)]
    out = sys.stdout.buffer
    header = run.get("header")
    if header is not None:
        out.write((json.dumps(header) + "\n").encode())
        out.flush()
        samples = int(header["rate"] * 0.02)
        frame = b"".join(
            int(8000 * math.sin(i / 5)).to_bytes(2, "little", signed=True) * header["channels"]
            for i in range(samples)
        )
        for _ in range(run.get("chunks", 0)):
            out.write(frame)
            out.flush()
            time.sleep(0.005)
    if run.get("hang"):
        time.sleep(60)
    sys.stderr.write(run.get("stderr", ""))
    return int(run.get("exit", 0))


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 2: Write the failing tests** (append to `tests/test_app_capture.py`)

```python
import asyncio
import subprocess
import sys
from pathlib import Path
from typing import Any

from sophist.capture.app_capture import AppCapture, AppCaptureUnsupported, _kill_with_parent, _close_handle

FAKE = Path(__file__).with_name("fake_capture_helper.py")
H16 = {"rate": 16000, "channels": 1, "format": "s16"}
DISCORD = {"supported": True, "build": 26200, "apps": [{"pid": 111, "exe": "Discord.exe", "active": True}]}


def _capture(tmp_path: Path, captures: list[dict[str, Any]], listing: dict[str, Any] = DISCORD, **kw: Any) -> tuple[AppCapture, Path]:
    script = tmp_path / "script.json"
    script.write_text(json.dumps({"list": listing, "captures": captures}))
    kw.setdefault("reconnect_s", 0.05)
    return AppCapture(helper=[sys.executable, str(FAKE), str(script)], **kw), script


async def _take(cap: AppCapture, n: int, timeout: float = 10.0) -> list[Any]:
    got: list[Any] = []

    async def pull() -> None:
        async for f in cap.frames():
            got.append(f)
            if len(got) >= n:
                return

    await asyncio.wait_for(pull(), timeout)
    return got


async def test_start_streams_16k_frames(tmp_path: Path) -> None:
    cap, _ = _capture(tmp_path, [{"header": H16, "chunks": 5, "hang": True}])
    app = await cap.start("discord.exe")
    assert app.exe == "Discord.exe" and app.pid == 111
    frames = await _take(cap, 5)
    assert all(f.sample_rate == 16000 and f.channels == 1 for f in frames)
    assert all(len(f.pcm) == 320 * 4 for f in frames)
    await cap.stop()


async def test_48k_stereo_is_converted(tmp_path: Path) -> None:
    cap, _ = _capture(tmp_path, [{"header": {"rate": 48000, "channels": 2, "format": "s16"}, "chunks": 3, "hang": True}])
    await cap.start("Discord.exe")
    frames = await _take(cap, 3)
    assert all(len(f.pcm) == 320 * 4 for f in frames)
    await cap.stop()


async def test_not_running_is_a_clear_error(tmp_path: Path) -> None:
    cap, _ = _capture(tmp_path, [], listing={"supported": True, "build": 26200, "apps": []})
    with pytest.raises(AppCaptureError, match="Discord isn't running"):
        await cap.start("Discord.exe")


async def test_old_windows_is_unsupported(tmp_path: Path) -> None:
    cap, _ = _capture(tmp_path, [], listing={**DISCORD, "supported": False})
    with pytest.raises(AppCaptureUnsupported, match="Windows 11"):
        await cap.start("Discord.exe")


async def test_helper_exit_before_header(tmp_path: Path) -> None:
    cap, _ = _capture(tmp_path, [{"header": None, "exit": 4, "stderr": "0x80070005"}])
    with pytest.raises(AppCaptureError, match="wouldn't let Sophist listen to Discord"):
        await cap.start("Discord.exe")


async def test_header_timeout(tmp_path: Path) -> None:
    cap, _ = _capture(tmp_path, [{"header": None, "hang": True}], header_timeout=0.5)
    with pytest.raises(AppCaptureError, match="didn't start"):
        await cap.start("Discord.exe")


async def test_reconnects_when_app_restarts(tmp_path: Path) -> None:
    cap, script = _capture(tmp_path, [
        {"header": H16, "chunks": 3, "exit": 0},
        {"header": H16, "chunks": 3, "hang": True},
    ])
    await cap.start("Discord.exe")
    frames = await _take(cap, 6)
    assert len(frames) == 6
    assert script.with_suffix(".pids").read_text().split() == ["111", "111"]
    await cap.stop()


async def test_stop_ends_frames(tmp_path: Path) -> None:
    cap, _ = _capture(tmp_path, [{"header": H16, "chunks": 1, "hang": True}])
    await cap.start("Discord.exe")
    await _take(cap, 1)

    async def drain() -> None:
        async for _ in cap.frames():
            pass

    drainer = asyncio.create_task(drain())
    await cap.stop()
    await asyncio.wait_for(drainer, 5)


def test_job_object_kills_helper_when_closed() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        job = _kill_with_parent(proc.pid)
        assert job is not None
        _close_handle(job)
        assert proc.wait(timeout=5) != 0
    finally:
        if proc.poll() is None:
            proc.kill()
```

- [ ] **Step 3: Run to verify failure**

Run: `PYTHONPATH=src C:/Users/user1/Documents/source/sophist-collab/.venv/Scripts/python.exe -m pytest tests/test_app_capture.py -v`
Expected: FAIL, `ImportError: cannot import name 'AppCapture'`

- [ ] **Step 4: Implement**

Add to `src/sophist/capture/base.py`:

```python
from typing import Protocol


class FrameSource(Protocol):
    """Anything that yields 16 kHz mono AudioFrames: WasapiCapture, AppCapture."""

    def frames(self) -> AsyncIterator[AudioFrame]: ...
```

Add to `src/sophist/capture/app_capture.py` (imports at the top: `asyncio`, `ctypes`, `subprocess`, `time`, `from collections.abc import AsyncIterator, Sequence`, `from ctypes import wintypes`, `from .base import AudioFrame`):

```python
_CHUNK_S = 0.020

# Job Object plumbing: the helper joins a job that Windows kills when
# Sophist's handle to it closes, including when Sophist crashes.
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001


class _IoCounters(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
    )]


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _kernel32() -> ctypes.WinDLL:
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.OpenProcess.restype = wintypes.HANDLE
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k


def _kill_with_parent(pid: int) -> int | None:
    """Put `pid` in a kill-on-close Job Object. Returns the job handle, or
    None if Windows refused (the helper then only dies via stop())."""
    k = _kernel32()
    job = k.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _ExtendedLimits()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    proc = k.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
    ok = bool(proc) and bool(k.SetInformationJobObject(
        job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info)
    )) and bool(k.AssignProcessToJobObject(job, proc))
    if proc:
        k.CloseHandle(proc)
    if not ok:
        logger.warning("app_capture.job_object_failed", error=ctypes.get_last_error())
        k.CloseHandle(job)
        return None
    return int(job)


def _close_handle(handle: int) -> None:
    _kernel32().CloseHandle(handle)


def helper_available() -> bool:
    return HELPER_PATH.is_file()


class AppCapture:
    """Frames from one app's audio, via sophist-capture.exe.

    Same frames() contract as WasapiCapture. If the app exits mid-call
    (Discord restarting), it looks the exe up again every `reconnect_s`
    seconds and carries on without ending the frame stream.
    """

    def __init__(
        self,
        sample_rate: int = 16000,
        helper: Sequence[str] | None = None,
        header_timeout: float = 5.0,
        reconnect_s: float = 2.0,
    ) -> None:
        self._sample_rate = sample_rate
        self._helper = list(helper) if helper is not None else [str(HELPER_PATH)]
        self._header_timeout = header_timeout
        self._reconnect_s = reconnect_s
        self._queue: asyncio.Queue[AudioFrame | None] | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._job: int | None = None
        self._task: asyncio.Task[None] | None = None
        self._exe = ""
        self._start_time = 0.0

    async def _exec(self, *args: str) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            *self._helper, *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

    async def list_apps(self) -> AppList:
        proc = await self._exec("list")
        try:
            out, err = await asyncio.wait_for(proc.communicate(), 10)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise AppCaptureError("sophist-capture.exe took too long to list apps.") from None
        if proc.returncode != 0:
            raise AppCaptureError(
                f"Couldn't list apps: {err.decode(errors='replace').strip() or f'exit {proc.returncode}'}"
            )
        try:
            return parse_app_list(out)
        except (ValueError, KeyError, TypeError, AttributeError):
            raise AppCaptureError(f"sophist-capture.exe sent an unreadable app list: {out[:200]!r}") from None

    async def start(self, exe: str) -> AudioApp:
        if self._task is not None:
            raise RuntimeError("App capture already started. Call stop() first.")
        apps = await self.list_apps()
        if not apps.supported:
            raise AppCaptureUnsupported(exit_message(EXIT_UNSUPPORTED, exe, ""))
        app = apps.find(exe)
        if app is None:
            raise AppCaptureError(exit_message(EXIT_NO_PROCESS, exe, ""))
        self._exe = app.exe
        self._queue = asyncio.Queue(maxsize=4096)
        self._start_time = time.monotonic()
        fmt = await self._spawn(app.pid)
        self._task = asyncio.create_task(self._run(fmt))
        logger.info("app_capture.started", exe=app.exe, pid=app.pid, rate=fmt.rate, channels=fmt.channels)
        return app

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        logger.info("app_capture.stopped", exe=self._exe)

    async def frames(self) -> AsyncIterator[AudioFrame]:
        if self._queue is None:
            raise RuntimeError("Call start() before iterating frames().")
        queue = self._queue
        while (frame := await queue.get()) is not None:
            yield frame

    async def _spawn(self, pid: int) -> StreamFormat:
        proc = await self._exec("capture", "--pid", str(pid))
        self._proc = proc
        self._job = _kill_with_parent(proc.pid)
        assert proc.stdout is not None
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), self._header_timeout)
        except TimeoutError:
            await self._kill()
            raise AppCaptureError(
                f"sophist-capture.exe didn't start listening to {app_display_name(self._exe)} "
                f"within {self._header_timeout:g} s."
            ) from None
        if not line:
            code = await proc.wait()
            err = await self._stderr(proc)
            await self._kill()
            cls = AppCaptureUnsupported if code == EXIT_UNSUPPORTED else AppCaptureError
            raise cls(exit_message(code, self._exe, err))
        try:
            return parse_header(line)
        except AppCaptureError:
            await self._kill()
            raise

    async def _run(self, fmt: StreamFormat) -> None:
        queue = self._queue
        assert queue is not None
        try:
            while True:
                code, err = await self._pump(fmt)
                logger.info("app_capture.helper_exited", exe=self._exe, code=code, stderr=err)
                if code == EXIT_UNSUPPORTED:
                    return
                fmt = await self._reconnect()
        finally:
            await self._kill()
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                pass

    async def _reconnect(self) -> StreamFormat:
        while True:
            await asyncio.sleep(self._reconnect_s)
            try:
                app = (await self.list_apps()).find(self._exe)
                if app is not None:
                    fmt = await self._spawn(app.pid)
                    logger.info("app_capture.reconnected", exe=self._exe, pid=app.pid)
                    return fmt
            except AppCaptureUnsupported:
                raise
            except AppCaptureError as e:
                logger.warning("app_capture.reconnect_failed", exe=self._exe, error=str(e))

    async def _pump(self, fmt: StreamFormat) -> tuple[int, str]:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        chunk = max(1, int(fmt.rate * _CHUNK_S)) * fmt.frame_bytes
        while True:
            try:
                data = await proc.stdout.readexactly(chunk)
            except asyncio.IncompleteReadError as e:
                tail = e.partial[: len(e.partial) - len(e.partial) % fmt.frame_bytes]
                self._emit(tail, fmt)
                break
            self._emit(data, fmt)
        code = await proc.wait()
        err = await self._stderr(proc)
        await self._kill()
        return code, err

    def _emit(self, pcm: bytes, fmt: StreamFormat) -> None:
        if not pcm or self._queue is None:
            return
        samples = pcm_to_mono_f32(pcm, fmt, self._sample_rate)
        frame = AudioFrame(
            pcm=samples.tobytes(),
            sample_rate=self._sample_rate,
            channels=1,
            timestamp_seconds=time.monotonic() - self._start_time,
        )
        try:
            self._queue.put_nowait(frame)
        except asyncio.QueueFull:
            pass  # consumer can't keep up; drop, same as WasapiCapture

    @staticmethod
    async def _stderr(proc: asyncio.subprocess.Process) -> str:
        if proc.stderr is None:
            return ""
        return (await proc.stderr.read()).decode(errors="replace").strip()

    async def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        job, self._job = self._job, None
        if job is not None:
            _close_handle(job)
```

- [ ] **Step 5: Run tests**

Run: `PYTHONPATH=src C:/Users/user1/Documents/source/sophist-collab/.venv/Scripts/python.exe -m pytest tests/test_app_capture.py -v`
Expected: all PASS

Run: `C:/Users/user1/Documents/source/sophist-collab/.venv/Scripts/python.exe -m mypy src/sophist/capture/`
Expected: no errors

- [ ] **Step 6: Commit**

```bash
git add src/sophist/capture/app_capture.py src/sophist/capture/base.py tests/fake_capture_helper.py tests/test_app_capture.py
git commit -m "feat(capture): AppCapture runs the helper and survives app restarts"
```

---

### Task 4: Orchestrator routing and fallbacks

**Files:**
- Modify: `src/sophist/context.py` (add `capture_app`)
- Modify: `src/sophist/cli.py:137` (build `AppCapture` when the helper exists)
- Modify: `src/sophist/orchestrator.py` (`start(..., app=None)`, `stop()`, `_stream_loop` type)
- Test: `tests/test_orchestrator_app_capture.py`

**Interfaces:**
- Consumes: `AppCapture`, `AppCaptureError`, `AppCaptureUnsupported`, `AudioApp`, `helper_available`, `FrameSource`.
- Produces: `CaptureOrchestrator.start(loopback_device_index: int | None, mic_device_index: int | None, app: str | None = None) -> None`; `capture.state` payload gains `"app": str | None` and `device_name` is the app's name when listening to one app; `Context.capture_app: AppCapture | None`.

- [ ] **Step 1: Write the failing tests**

```python
"""CaptureOrchestrator: listening to one app, and the two fallbacks."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from sophist.capture.app_capture import AppCaptureError, AppCaptureUnsupported, AudioApp
from sophist.config import Config
from sophist.event_bus import Topics
from sophist.orchestrator import CaptureOrchestrator


class FakeSource:
    def __init__(self, start_result: Any = None, error: Exception | None = None) -> None:
        self.start = AsyncMock(return_value=start_result, side_effect=error)
        self.stop = AsyncMock()

    async def frames(self) -> AsyncIterator[Any]:
        return
        yield


class FakeVad:
    async def segment(self, frames: AsyncIterator[Any]) -> AsyncIterator[Any]:
        async for _ in frames:
            pass
        return
        yield


def _ctx(capture_app: Any) -> SimpleNamespace:
    return SimpleNamespace(
        config=Config(),
        bus=SimpleNamespace(publish=AsyncMock()),
        speaker_registry=None,
        discord_rpc=None,
        collab_pipeline=None,
        synthesizer=None,
        turn_aggregator=None,
        diarizer=None,
        transcriber=None,
        capture_loopback=FakeSource(),
        capture_mic=None,
        capture_app=capture_app,
        vad_loopback=FakeVad(),
        vad_mic=None,
    )


def _published(ctx: SimpleNamespace, topic: str) -> list[dict[str, Any]]:
    return [c.args[1] for c in ctx.bus.publish.await_args_list if c.args[0] == topic]


async def test_app_replaces_loopback() -> None:
    ctx = _ctx(FakeSource(AudioApp(pid=7, exe="Discord.exe", active=True)))
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    await orch.start(None, None, app="Discord.exe")
    ctx.capture_app.start.assert_awaited_once_with("Discord.exe")
    ctx.capture_loopback.start.assert_not_awaited()
    state = _published(ctx, Topics.CAPTURE_STATE)[-1]
    assert state["app"] == "Discord.exe"
    assert state["device_name"] == "Discord"
    await orch.stop()
    ctx.capture_app.stop.assert_awaited()


async def test_no_app_uses_loopback() -> None:
    ctx = _ctx(FakeSource())
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    await orch.start(3, None)
    ctx.capture_loopback.start.assert_awaited_once_with(3)
    ctx.capture_app.start.assert_not_awaited()
    assert _published(ctx, Topics.CAPTURE_STATE)[-1]["app"] is None
    await orch.stop()


async def test_old_windows_falls_back_to_everything() -> None:
    ctx = _ctx(FakeSource(error=AppCaptureUnsupported("Listening to one app needs Windows 11.")))
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    await orch.start(None, None, app="Discord.exe")
    ctx.capture_loopback.start.assert_awaited_once_with(None)
    errors = _published(ctx, Topics.ERROR)
    assert any("Windows 11" in e["message"] and "everything you hear" in e["message"] for e in errors)
    assert _published(ctx, Topics.CAPTURE_STATE)[-1]["app"] is None
    await orch.stop()


async def test_missing_helper_falls_back_to_everything() -> None:
    ctx = _ctx(None)
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    await orch.start(None, None, app="Discord.exe")
    ctx.capture_loopback.start.assert_awaited_once_with(None)
    assert any("sophist-capture.exe" in e["message"] for e in _published(ctx, Topics.ERROR))
    await orch.stop()


async def test_app_not_running_fails_start() -> None:
    ctx = _ctx(FakeSource(error=AppCaptureError("Discord isn't running. Open it, or pick Everything you hear.")))
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="Discord isn't running"):
        await orch.start(None, None, app="Discord.exe")
    ctx.capture_loopback.start.assert_not_awaited()
    await orch.stop()
```

- [ ] **Step 2: Run to verify failure**

Run: `PYTHONPATH=src C:/Users/user1/Documents/source/sophist-collab/.venv/Scripts/python.exe -m pytest tests/test_orchestrator_app_capture.py -v`
Expected: FAIL, `TypeError: ... got an unexpected keyword argument 'app'`

- [ ] **Step 3: Implement**

`src/sophist/context.py`: under `TYPE_CHECKING` add `from .capture.app_capture import AppCapture`; add the field after `capture_mic`:

```python
    # Per-app capture (sophist-capture.exe). None when the helper exe is
    # missing; the orchestrator then listens to everything instead.
    capture_app: AppCapture | None = field(default=None, repr=False)
```

`src/sophist/cli.py` after line 138:

```python
    if helper_available():
        ctx.capture_app = AppCapture(sample_rate=cfg.capture.sample_rate)
    else:
        logger.warning("app_capture.helper_missing", path=str(HELPER_PATH))
```
with `from .capture.app_capture import HELPER_PATH, AppCapture, helper_available` at the top.

`src/sophist/orchestrator.py`:

- Imports: `from .capture.app_capture import AppCaptureUnsupported` and, under `TYPE_CHECKING`, `from .capture.base import FrameSource`.
- Signature: `async def start(self, loopback_device_index: int | None, mic_device_index: int | None, app: str | None = None) -> None:`
- Replace the loopback block (`if ctx.capture_loopback is None ...` through the `_stream_loop` task append) with:

```python
        if ctx.capture_loopback is None or ctx.vad_loopback is None:
            raise RuntimeError("Loopback capture not initialized.")
        loop_source: FrameSource | None = None
        app_exe: str | None = None
        if app:
            if ctx.capture_app is None:
                await self._app_fallback(
                    "sophist-capture.exe is missing, so Sophist can't listen to just one app. "
                    "Reinstall, or run scripts/build_app_capture.ps1."
                )
            else:
                try:
                    started = await ctx.capture_app.start(app)
                except AppCaptureUnsupported as e:
                    await self._app_fallback(str(e))
                else:
                    loop_source = ctx.capture_app
                    app_exe = started.exe
                    loopback_name = started.name
        if loop_source is None:
            await ctx.capture_loopback.start(loopback_device_index)
            loop_source = ctx.capture_loopback
        self._start_partials("loopback", ctx.vad_loopback, gate)
        self._tasks.append(asyncio.create_task(
            self._stream_loop(loop_source, ctx.vad_loopback, "loopback")
        ))
```

  (`AppCaptureError` other than unsupported, e.g. "Discord isn't running", propagates. It is a `RuntimeError`, so the API turns it into a 400.)

- Add `"app": app_exe,` to the `listening` `CAPTURE_STATE` payload.
- Add the helper method:

```python
    async def _app_fallback(self, reason: str) -> None:
        logger.warning("orchestrator.app_capture_fallback", reason=reason)
        await self._ctx.bus.publish(Topics.ERROR, {
            "source": "app_capture",
            "message": f"{reason} Listening to everything you hear instead.",
        })
```

- In `stop()`, after stopping `capture_loopback`:

```python
        if ctx.capture_app is not None:
            await ctx.capture_app.stop()
```

- `_stream_loop(self, capture: FrameSource, ...)` instead of `WasapiCapture`.

- [ ] **Step 4: Run tests**

Run: `PYTHONPATH=src C:/Users/user1/Documents/source/sophist-collab/.venv/Scripts/python.exe -m pytest tests/test_orchestrator_app_capture.py tests/test_orchestrator_source_tagging.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add src/sophist/context.py src/sophist/cli.py src/sophist/orchestrator.py tests/test_orchestrator_app_capture.py
git commit -m "feat(capture): route the call stream through one app when asked"
```

---

### Task 5: API routes and `list-devices`

**Files:**
- Modify: `src/sophist/server/routes_api.py` (`CaptureStart.app`, `GET /api/capture/apps`)
- Modify: `src/sophist/cli.py` (`_list_devices` prints apps)
- Modify: `docs/sidekick-contract.md` (the new endpoint and `capture.state.app`)
- Test: `tests/test_routes_app_capture.py`

**Interfaces:**
- Consumes: `Context.capture_app`, `AppCapture.list_apps()`, `CaptureOrchestrator.start(..., app=)`.
- Produces: `GET /api/capture/apps` → `{"supported": bool, "reason": str | null, "apps": [{"exe": str, "name": str, "pid": int, "active": bool}]}`; `POST /api/capture/start` body accepts `"app": str | null`.

- [ ] **Step 1: Write the failing tests**

```python
"""/api/capture/apps and the app field on /api/capture/start."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI

from sophist.capture.app_capture import AppCaptureError, AppList, AudioApp
from sophist.config import Config
from sophist.context import Context
from sophist.event_bus import EventBus
from sophist.server.routes_api import build_api_router


def _client(ctx: Context) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(build_api_router(ctx), prefix="/api")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_apps_listed() -> None:
    ctx = Context(config=Config(), bus=EventBus())
    ctx.capture_app = SimpleNamespace(list_apps=AsyncMock(return_value=AppList(True, [  # type: ignore[assignment]
        AudioApp(pid=7, exe="Discord.exe", active=True),
    ])))
    async with _client(ctx) as c:
        r = await c.get("/api/capture/apps")
    assert r.json() == {"supported": True, "reason": None, "apps": [
        {"exe": "Discord.exe", "name": "Discord", "pid": 7, "active": True},
    ]}


async def test_apps_unsupported_has_reason() -> None:
    ctx = Context(config=Config(), bus=EventBus())
    ctx.capture_app = SimpleNamespace(list_apps=AsyncMock(return_value=AppList(False, [])))  # type: ignore[assignment]
    async with _client(ctx) as c:
        body = (await c.get("/api/capture/apps")).json()
    assert body["supported"] is False
    assert "Windows 11" in body["reason"]


async def test_apps_without_helper() -> None:
    ctx = Context(config=Config(), bus=EventBus())
    async with _client(ctx) as c:
        body = (await c.get("/api/capture/apps")).json()
    assert body == {"supported": False, "reason": "sophist-capture.exe is missing.", "apps": []}


async def test_apps_helper_error_is_not_a_500() -> None:
    ctx = Context(config=Config(), bus=EventBus())
    ctx.capture_app = SimpleNamespace(list_apps=AsyncMock(side_effect=AppCaptureError("boom")))  # type: ignore[assignment]
    async with _client(ctx) as c:
        r = await c.get("/api/capture/apps")
    assert r.status_code == 200
    assert r.json()["reason"] == "boom"


async def test_start_passes_app_and_reports_not_running() -> None:
    ctx = Context(config=Config(), bus=EventBus())
    ctx.orchestrator = SimpleNamespace(start=AsyncMock())  # type: ignore[assignment]
    async with _client(ctx) as c:
        r = await c.post("/api/capture/start", json={"app": "Discord.exe", "mic_device_index": 2})
        assert r.status_code == 200
        ctx.orchestrator.start.assert_awaited_once_with(
            loopback_device_index=None, mic_device_index=2, app="Discord.exe"
        )
        ctx.orchestrator.start = AsyncMock(side_effect=AppCaptureError("Discord isn't running."))  # type: ignore[union-attr]
        r = await c.post("/api/capture/start", json={"app": "Discord.exe"})
    assert r.status_code == 400
    assert r.json()["detail"] == "Discord isn't running."
```

- [ ] **Step 2: Run to verify failure**

Run: `PYTHONPATH=src C:/Users/user1/Documents/source/sophist-collab/.venv/Scripts/python.exe -m pytest tests/test_routes_app_capture.py -v`
Expected: FAIL (404 on `/api/capture/apps`)

- [ ] **Step 3: Implement**

`routes_api.py`:
- Import: `from ..capture.app_capture import EXIT_UNSUPPORTED, AppCaptureError, exit_message`
- `CaptureStart` gains `app: str | None = None` with a comment: `# Exe name of the one app to listen to (e.g. "Discord.exe"); null = everything.`
- Pass `app=body.app` to `ctx.orchestrator.start(...)`.
- New route next to `/devices`:

```python
    @router.get("/capture/apps")
    async def list_capture_apps() -> dict:
        """Apps with an audio session right now, for the "Call audio" picker."""
        if ctx.capture_app is None:
            return {"supported": False, "reason": "sophist-capture.exe is missing.", "apps": []}
        try:
            found = await ctx.capture_app.list_apps()
        except AppCaptureError as e:
            logger.warning("api.app_list_failed", error=str(e))
            return {"supported": False, "reason": str(e), "apps": []}
        return {
            "supported": found.supported,
            "reason": None if found.supported else exit_message(EXIT_UNSUPPORTED, "", ""),
            "apps": [
                {"exe": a.exe, "name": a.name, "pid": a.pid, "active": a.active}
                for a in found.apps
            ],
        }
```

`cli.py` `_list_devices`, after the loopback table: when `helper_available()`, run `AppCapture().list_apps()` and print a "Apps playing audio (capture one with the Call audio picker)" table of name / exe / pid / playing, or the unsupported reason. Match the existing `rich` table style used for the loopback devices in that function.

`docs/sidekick-contract.md`: add a row for `GET /api/capture/apps` to the REST table, and note `app` (exe name or null) on `capture.state`.

- [ ] **Step 4: Run tests**

Run: `PYTHONPATH=src C:/Users/user1/Documents/source/sophist-collab/.venv/Scripts/python.exe -m pytest tests/test_routes_app_capture.py tests/test_routes_brain.py -q`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add src/sophist/server/routes_api.py src/sophist/cli.py docs/sidekick-contract.md tests/test_routes_app_capture.py
git commit -m "feat(api): list apps and start capture on one app"
```

---

### Task 6: "Just one app" in the Call audio picker

**Files:**
- Create: `web/static/js/logic/apps.js`
- Test: `web/tests/apps.test.js`
- Modify: `web/static/js/capture.js` (load apps, prefs, fill the select, send `app`)
- Modify: `web/static/js/settings.js` (Settings → Audio uses the same fill + hint)
- Modify: `web/static/js/demo.js` (stub `/api/capture/apps`, honour `app` on start)

**Interfaces:**
- Consumes: `GET /api/capture/apps`, `POST /api/capture/start {app}`.
- Produces (apps.js): `APP_PREFIX = "app:"`, `DEFAULT_APP = "Discord.exe"`, `sameExe(a, b) -> bool`, `appName(exe) -> string`, `resolveApp(raw, apps) -> string | null`, `appOptions(apps, selected) -> [{value, label}]`, `parseCallAudio(value) -> {app, loopback}`; (capture.js) `fillCallAudio(select, devices, apps, {loopback, app})`, `store.apps`.

- [ ] **Step 1: Write the failing tests**

`web/tests/apps.test.js`:

```js
import { test } from "node:test";
import assert from "node:assert/strict";
import { APP_PREFIX, appName, appOptions, parseCallAudio, resolveApp, sameExe } from "../static/js/logic/apps.js";

const APPS = { supported: true, apps: [
  { exe: "Discord.exe", name: "Discord", pid: 7, active: true },
  { exe: "chrome.exe", name: "chrome", pid: 9, active: false },
] };

test("first run picks Discord when it's there", () => {
  assert.equal(resolveApp({}, APPS), "Discord.exe");
  assert.equal(resolveApp({}, { supported: true, apps: [APPS.apps[1]] }), null);
});

test("a saved choice wins, including 'a device'", () => {
  assert.equal(resolveApp({ app: "chrome.exe" }, APPS), "chrome.exe");
  assert.equal(resolveApp({ app: null }, APPS), null);
});

test("unsupported or unknown app list means no app", () => {
  assert.equal(resolveApp({ app: "Discord.exe" }, { supported: false, apps: [] }), null);
  assert.equal(resolveApp({}, null), null);
});

test("exe names match without case", () => {
  assert.ok(sameExe("discord.EXE", "Discord.exe"));
  assert.ok(!sameExe("Discord.exe", "chrome.exe"));
  assert.equal(appName("Discord.exe"), "Discord");
});

test("options mark what's playing and keep a missing saved app", () => {
  assert.deepEqual(appOptions(APPS, "Discord.exe"), [
    { value: `${APP_PREFIX}Discord.exe`, label: "Discord · playing" },
    { value: `${APP_PREFIX}chrome.exe`, label: "chrome" },
  ]);
  const opts = appOptions({ supported: true, apps: [] }, "discord.exe");
  assert.deepEqual(opts, [{ value: `${APP_PREFIX}discord.exe`, label: "discord (not running)" }]);
  assert.deepEqual(appOptions({ supported: false, apps: APPS.apps }, "Discord.exe"), []);
});

test("select values parse back to prefs", () => {
  assert.deepEqual(parseCallAudio("app:Discord.exe"), { app: "Discord.exe" });
  assert.deepEqual(parseCallAudio(""), { app: null, loopback: null });
  assert.deepEqual(parseCallAudio("4"), { app: null, loopback: 4 });
});
```

- [ ] **Step 2: Run to verify failure**

Run: `node --test web/tests/apps.test.js`
Expected: FAIL, cannot find module `apps.js`

- [ ] **Step 3: Implement `web/static/js/logic/apps.js`**

```js
// "Call audio" can be one app (per-app capture) or an output device.
// Select values: "app:<exe>" for an app, "" for the default output, or a
// device index.

export const APP_PREFIX = "app:";
// Picked on first run when it's playing or open. Most calls are Discord.
export const DEFAULT_APP = "Discord.exe";

export function sameExe(a, b) {
  return (a || "").toLowerCase() === (b || "").toLowerCase();
}

export function appName(exe) {
  return /\.exe$/i.test(exe || "") && exe.length > 4 ? exe.slice(0, -4) : exe;
}

// The app to listen to, or null for a device. raw.app is undefined until
// the user picks something, null once they pick a device.
export function resolveApp(raw, apps) {
  if (!apps?.supported) return null;
  if (raw?.app === undefined) {
    return (apps.apps || []).some((a) => sameExe(a.exe, DEFAULT_APP)) ? DEFAULT_APP : null;
  }
  return raw.app || null;
}

export function appOptions(apps, selected) {
  if (!apps?.supported) return [];
  const opts = (apps.apps || []).map((a) => ({
    value: APP_PREFIX + a.exe,
    label: a.name + (a.active ? " · playing" : ""),
  }));
  if (selected && !(apps.apps || []).some((a) => sameExe(a.exe, selected))) {
    opts.push({ value: APP_PREFIX + selected, label: `${appName(selected)} (not running)` });
  }
  return opts;
}

export function parseCallAudio(value) {
  if (value.startsWith(APP_PREFIX)) return { app: value.slice(APP_PREFIX.length) };
  return { app: null, loopback: value === "" ? null : Number(value) };
}
```

- [ ] **Step 4: Run tests**

Run: `node --test web/tests/apps.test.js`
Expected: all PASS

- [ ] **Step 5: Wire it into capture.js and settings.js**

`capture.js`:
- Import `{ APP_PREFIX, appOptions, parseCallAudio, resolveApp, sameExe }` from `./logic/apps.js`.
- Add `fillCallAudio`, exported, used by both pickers:

```js
export function fillCallAudio(select, devices, apps, { loopback, app }) {
  fillDeviceSelect(select, devices, { loopback: true, value: loopback });
  const appOpts = appOptions(apps, app);
  if (appOpts.length) {
    const outputs = h("optgroup", { label: "Everything you hear" }, ...select.children);
    const group = h("optgroup", { label: "Just one app" },
      ...appOpts.map((o) => h("option", { value: o.value }, o.label)));
    select.replaceChildren(group, outputs);
  }
  if (app) {
    const match = [...select.options].find((o) => o.value.startsWith(APP_PREFIX) && sameExe(o.value.slice(APP_PREFIX.length), app));
    if (match) select.value = match.value;
  }
}
```

- `prefs()` returns `{ loopback: r.loopback, mic: resolveMic(r, store.devices), app: resolveApp(r, store.apps) }`.
- `setPrefs(next)` keeps the raw `app` so "never chosen" survives other changes:
  `const r = rawPrefs(); const cur = prefs(); storageSet(AUDIO_KEY, { ...cur, app: r.app, ...next });`
- `loadDevices()` also fetches `/api/capture/apps` in parallel; on failure `store.apps = { supported: false, reason: null, apps: [] }`.
- `renderDevices()` uses `fillCallAudio(frLoop, store.devices, store.apps, { loopback: p.loopback, app: p.app })`.
- `frLoop` change handler: `setPrefs(parseCallAudio(frLoop.value))`.
- `start()` sends `{ loopback_device_index: p.loopback, mic_device_index: p.mic, app: p.app }`.
- `store.apps` starts `null` (in `store.js` next to `devices`).

`settings.js`:
- Import `fillCallAudio` and `parseCallAudio`; `el.loop` change → `ctx.capture.setPrefs(parseCallAudio(el.loop.value))`.
- `fillAudio()` uses `fillCallAudio(el.loop, store.devices, store.apps, { loopback: p.loopback, app: p.app })`.
- Hint: when `store.apps && !store.apps.supported && store.apps.reason`, append ` ${store.apps.reason}` to the non-listening hint.

`demo.js`:
- `case "/api/capture/apps": return { supported: true, reason: null, apps: [{ exe: "Discord.exe", name: "Discord", pid: 4242, active: true }, { exe: "chrome.exe", name: "chrome", pid: 5151, active: false }] };`
- In the demo `POST /api/capture/start` handler, when `body.app` is set use its name (exe without `.exe`) as `device_name` and put `app: body.app` on the capture state.

- [ ] **Step 6: Run the full UI suite and check in the browser**

Run: `node --test "web/tests/*.test.js"`
Expected: all PASS

Serve the worktree's `web/static` on 8773 (`uv run python -m http.server 8773 --directory web/static`, background) and open `http://localhost:8773/?demo=1`. Check: first-run "Call audio" shows a "Just one app" group with "Discord · playing" selected; picking "Default output" and reloading keeps it; Settings → Audio shows the same select. Dark mode and phone width look right.

- [ ] **Step 7: Commit**

```bash
git add web/static/js/logic/apps.js web/tests/apps.test.js web/static/js/capture.js web/static/js/settings.js web/static/js/demo.js web/static/js/store.js
git commit -m "feat(ui): pick one app as call audio, Discord by default"
```

---

### Task 7: Docs and full verification

**Files:**
- Modify: `docs/manual-testing.md` (a "Listen to one app" checklist)
- Modify: `README.md` (one short paragraph where capture is described)
- Modify: `CLAUDE.md` (project shape: the helper exists; `capture.state` has `app`)

- [ ] **Step 1: Write the docs**

`docs/manual-testing.md`, new section:

```markdown
## Listen to one app

1. Join a Discord call and play a YouTube video in a browser at the same time.
2. In Sophist, set Call audio to "Discord · playing" and press Start.
3. Expect: call lines in the transcript; nothing from the video.
4. Quit Discord fully (tray → Quit) and reopen it; rejoin the call.
   Expect: the transcript picks back up within a few seconds, with no restart.
5. Stop, set Call audio to a Discord that isn't running, press Start.
   Expect: "Discord isn't running. Open it, or pick Everything you hear."
6. End sophist.exe from Task Manager. Expect: no sophist-capture.exe left
   in Task Manager.
```

`README.md`: next to the capture description, one paragraph: Sophist can listen to just one app (Windows 11 / Windows 10 build 20348+); pick it under Call audio; Discord is picked automatically when it's open; rebuild the helper with `scripts/build_app_capture.ps1`.

`CLAUDE.md`: in "Project shape", under capture paths, add a bullet: per-app process loopback via `sophist-capture.exe` (`native/app_capture/`, built by `scripts/build_app_capture.ps1`, committed under `src/sophist/capture/bin/`). In "Event topics", add `app` to `capture.state`.

- [ ] **Step 2: Full verification**

Run: `PYTHONPATH=src C:/Users/user1/Documents/source/sophist-collab/.venv/Scripts/python.exe -m pytest tests/ -q`
Expected: all pass (count = previous + new)

Run: `C:/Users/user1/Documents/source/sophist-collab/.venv/Scripts/python.exe -m mypy`
Expected: no new errors compared to `main`

Run: `C:/Users/user1/Documents/source/sophist-collab/.venv/Scripts/python.exe -m ruff check src tests`
Expected: clean

Run: `node --test "web/tests/*.test.js"`
Expected: all pass

- [ ] **Step 3: Commit**

```bash
git add docs/manual-testing.md README.md CLAUDE.md
git commit -m "docs: listening to one app"
```
