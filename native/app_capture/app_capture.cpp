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
