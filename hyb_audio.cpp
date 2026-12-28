// Áudio só do PID (e filhos) via WASAPI Process Loopback -> PCM s16le 48k estéreo no stdout.
// Estados no stderr: AUDIO OK | AUDIO ATIVO | AUDIO SILENCIO | AUDIO FALHA <motivo>
// Declarações próprias: compila com MSVC e MinGW (zig), sem WRL.
#include <windows.h>
#include <audioclient.h>
#include <io.h>
#include <fcntl.h>
#include <cstdio>
#include <cstdlib>
#include <vector>
#pragma comment(lib, "ole32.lib")
#ifndef AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
#define AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM 0x80000000
#endif
static const GUID kUnknown = {0, 0, 0, {0xC0, 0, 0, 0, 0, 0, 0, 0x46}};
static const GUID kHandler = {0x41D949AB, 0x9862, 0x444A, {0x80, 0xF6, 0xC2, 0x61, 0x33, 0x4D, 0xA5, 0xEB}};
static const GUID kAgile = {0x94EA2B94, 0xE9CC, 0x49E0, {0xC0, 0xFF, 0xEE, 0x64, 0xCA, 0x8F, 0x5B, 0x90}};
static const GUID kClient = {0x1CB9AD4C, 0xDBFA, 0x4C32, {0xB1, 0x78, 0xC2, 0xF5, 0x68, 0xA7, 0x03, 0xB2}};
static const GUID kCapture = {0xC8ADBD64, 0xE71E, 0x48A0, {0xA4, 0xDE, 0x18, 0x5C, 0x39, 0x5C, 0xD3, 0x17}};
struct IOp : IUnknown { virtual HRESULT STDMETHODCALLTYPE GetActivateResult(HRESULT*, IUnknown**) = 0; };
struct Done : IUnknown {
    HANDLE ev = CreateEventW(0, 0, 0, 0);
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID id, void** p) override {
        if (IsEqualGUID(id, kUnknown) || IsEqualGUID(id, kHandler) || IsEqualGUID(id, kAgile)) { *p = this; return S_OK; }
        *p = 0;
        return E_NOINTERFACE;
    }
    ULONG STDMETHODCALLTYPE AddRef() override { return 2; }  // objeto estático
    ULONG STDMETHODCALLTYPE Release() override { return 1; }
    virtual HRESULT STDMETHODCALLTYPE ActivateCompleted(IOp*) { SetEvent(ev); return S_OK; }
};
struct Params { int type; DWORD pid; int mode; };  // 1 = process loopback; modo 0 = inclui a árvore
typedef HRESULT (WINAPI *ActivateFn)(LPCWSTR, REFIID, PROPVARIANT*, IUnknown*, IOp**);
#define CHECK(x) do { HRESULT h_ = (x); if (FAILED(h_)) { fprintf(stderr, "AUDIO FALHA 0x%08lx linha %d\n", h_, __LINE__); return 1; } } while (0)
static int fail(const char* why) { fprintf(stderr, "AUDIO FALHA %s\n", why); return 1; }
static int capture(DWORD pid, HANDLE target) {
    Params p{1, pid, 0};
    PROPVARIANT v{};
    v.vt = VT_BLOB;
    v.blob.cbSize = sizeof(p);
    v.blob.pBlobData = (BYTE*)&p;
    ActivateFn activate = (ActivateFn)GetProcAddress(LoadLibraryW(L"mmdevapi.dll"), "ActivateAudioInterfaceAsync");
    if (!activate) return fail("Windows sem ActivateAudioInterfaceAsync");
    static Done done;
    IOp* op = 0;
    CHECK(activate(L"VAD\\Process_Loopback", kClient, &v, &done, &op));
    if (WaitForSingleObject(done.ev, 5000) != WAIT_OBJECT_0) return fail("timeout na ativacao");
    HRESULT result = E_FAIL;
    IUnknown* unk = 0;
    CHECK(op->GetActivateResult(&result, &unk));
    CHECK(result);
    IAudioClient* client = 0;
    CHECK(unk->QueryInterface(kClient, (void**)&client));
    WAVEFORMATEX f{WAVE_FORMAT_PCM, 2, 48000, 192000, 4, 16, 0};
    CHECK(client->Initialize(AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_LOOPBACK | AUDCLNT_STREAMFLAGS_EVENTCALLBACK | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM, 2000000, 0, &f, 0));
    IAudioCaptureClient* cap = 0;
    CHECK(client->GetService(kCapture, (void**)&cap));
    HANDLE ready = CreateEventW(0, 0, 0, 0);
    CHECK(client->SetEventHandle(ready));
    CHECK(client->Start());
    fputs("AUDIO OK\n", stderr);
    ULONGLONG start = GetTickCount64(), sent = 0, loud = 0;
    int state = 0;
    std::vector<char> zero(48000 * 4, 0);
    while (WaitForSingleObject(target, 0) == WAIT_TIMEOUT) {
        WaitForSingleObject(ready, 10);
        UINT32 n = 0;
        HRESULT h;
        while (SUCCEEDED(h = cap->GetNextPacketSize(&n)) && n) {
            BYTE* d;
            DWORD flags;
            CHECK(cap->GetBuffer(&d, &n, &flags, 0, 0));
            bool silent = (flags & AUDCLNT_BUFFERFLAGS_SILENT) != 0;
            if (!silent)
                for (UINT32 i = 0; i < n * 2; i++)
                    if (((const short*)d)[i]) { loud = GetTickCount64(); break; }
            // áudio adiantado em relação ao relógio (deriva): descarta o pacote
            UINT32 w = sent > (GetTickCount64() - start) * 48 + 4800 ? 0 : n;
            size_t wrote = fwrite(silent ? zero.data() : (char*)d, 4, w, stdout);
            CHECK(cap->ReleaseBuffer(n));
            if (wrote != w) return 0;  // o FFmpeg fechou o pipe
            sent += w;
        }
        CHECK(h);
        // sem som o Windows não entrega pacotes: completa com silêncio para não perder a sincronia
        ULONGLONG now = GetTickCount64(), due = (now - start) * 48;
        if (due > sent + 4800) {
            size_t miss = (size_t)(due - sent - 2400 < 48000 ? due - sent - 2400 : 48000);
            if (fwrite(zero.data(), 4, miss, stdout) != miss) return 0;
            sent += miss;
        }
        if (fflush(stdout)) return 0;
        int s = loud && now - loud < 3000 ? 1 : now - start > 3000 ? 2 : 0;
        if (s && s != state) { fputs(s == 1 ? "AUDIO ATIVO\n" : "AUDIO SILENCIO\n", stderr); state = s; }
    }
    return fail("processo do emulador encerrou");
}
int main(int argc, char** argv) {
    setvbuf(stderr, 0, _IONBF, 0);
    _setmode(_fileno(stdout), _O_BINARY);
    DWORD pid = argc > 1 ? strtoul(argv[1], 0, 10) : 0;
    HANDLE target = pid ? OpenProcess(SYNCHRONIZE, FALSE, pid) : 0;
    if (!target) return fail("PID invalido");
    CHECK(CoInitializeEx(0, COINIT_MULTITHREADED));
    int r = capture(pid, target);
    CoUninitialize();
    CloseHandle(target);
    return r;
}
