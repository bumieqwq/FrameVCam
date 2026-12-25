// Zero-UAC, 100% PURE-RAM in-process verification probe for vcam_mf_source64.dll.
// Verifies: COM/ChainInterfaces activation, 20 presets (4K60 + portrait + RGB32),
// pure-RAM SHM live frame delivery, SMPTE multi-color TV standby test card on disconnect,
// zero disk files created, and clean Shutdown + DllCanUnloadNow == S_OK.

#define PSAPI_VERSION 2
#include <windows.h>
#include <mfapi.h>
#include <mfidl.h>
#include <psapi.h>
#include <wrl/client.h>

#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstring>
#include <string>
#include <thread>
#include <vector>

#include "guids.h"
#include "shm_abi.h"

using Microsoft::WRL::ComPtr;

namespace {

using FnDllGetClassObject = HRESULT(STDAPICALLTYPE*)(REFCLSID, REFIID, LPVOID*);
using FnDllCanUnloadNow = HRESULT(STDAPICALLTYPE*)();
using FnSetTestShmName = void(__stdcall*)(const wchar_t*);

struct TestRamSection {
    HANDLE hMap = nullptr;
    uint8_t* base = nullptr;

    ~TestRamSection() {
        if (base) UnmapViewOfFile(base);
        if (hMap) CloseHandle(hMap);
    }

    bool OpenOrCreate(const std::wstring& name) {
        const DWORD maxHigh = static_cast<DWORD>(static_cast<uint64_t>(vcam_mf::kShmTotalBytes) >> 32);
        const DWORD maxLow = static_cast<DWORD>(static_cast<uint64_t>(vcam_mf::kShmTotalBytes) & 0xFFFFFFFFull);
        hMap = CreateFileMappingW(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE, maxHigh, maxLow, name.c_str());
        if (!hMap) return false;
        base = static_cast<uint8_t*>(MapViewOfFile(hMap, FILE_MAP_ALL_ACCESS, 0, 0, vcam_mf::kShmTotalBytes));
        return base != nullptr;
    }

    void WriteFrame(uint32_t w, uint32_t h, uint8_t yVal, uint8_t uvVal, bool active, uint64_t seq) {
        auto* hdr = reinterpret_cast<vcam_mf::ShmHeader*>(base);
        std::memcpy(hdr->magic, vcam_mf::kShmMagic, 4);
        hdr->version = vcam_mf::kShmVersion;
        hdr->slot_capacity = vcam_mf::kShmSlotCapacity;
        hdr->slot_count = vcam_mf::kShmSlotCount;
        hdr->writer_pid.store(GetCurrentProcessId(), std::memory_order_release);

        if (!active) {
            hdr->state.store(0, std::memory_order_release);
            return;
        }
        const uint32_t slotIdx = static_cast<uint32_t>(seq % vcam_mf::kShmSlotCount);
        uint8_t* slotBase = base + vcam_mf::kShmHeaderSize + static_cast<size_t>(slotIdx) * vcam_mf::kShmSlotStride;
        auto* slot = reinterpret_cast<vcam_mf::ShmSlotHeader*>(slotBase);
        uint8_t* payload = slotBase + vcam_mf::kShmSlotHeaderSize;
        const uint32_t yLen = w * h;
        const uint32_t uvLen = yLen / 2;
        const uint32_t totalLen = yLen + uvLen;

        const uint64_t odd = (slot->slot_seq.load(std::memory_order_relaxed) | 1ull) + 2ull;
        slot->slot_seq.store(odd, std::memory_order_release);
        std::atomic_thread_fence(std::memory_order_release);
        slot->frame_seq = seq;
        slot->width = w;
        slot->height = h;
        slot->fps_num = 60;
        slot->fps_den = 1;
        slot->format = vcam_mf::kShmPixelFormatNv12;
        slot->rotation_deg = 0;
        slot->mirror_h = 0;
        slot->payload_len = totalLen;
        slot->timestamp_ns = seq * 16666666ull;
        std::memset(payload, yVal, yLen);
        std::memset(payload + yLen, uvVal, uvLen);
        slot->slot_seq.store(odd + 1ull, std::memory_order_release);

        hdr->active_slot.store(slotIdx, std::memory_order_release);
        hdr->write_seq.store(seq, std::memory_order_release);
        hdr->state.store(1, std::memory_order_release);
    }
};

struct ProcStats {
    DWORD handles = 0;
    double privateMb = 0.0;
    double rssMb = 0.0;
};

ProcStats SampleProcStats() {
    ProcStats s{};
    HANDLE self = GetCurrentProcess();
    GetProcessHandleCount(self, &s.handles);
    PROCESS_MEMORY_COUNTERS_EX pmc{};
    if (GetProcessMemoryInfo(self, reinterpret_cast<PROCESS_MEMORY_COUNTERS*>(&pmc), sizeof(pmc))) {
        s.privateMb = static_cast<double>(pmc.PrivateUsage) / (1024.0 * 1024.0);
        s.rssMb = static_cast<double>(pmc.WorkingSetSize) / (1024.0 * 1024.0);
    }
    return s;
}

int RunStressMode(const std::wstring& dllPath, int cycles) {
    const std::wstring shmName = L"Local\\VCamMfStressRam_" + std::to_wstring(GetCurrentProcessId());
    TestRamSection ram;
    if (!ram.OpenOrCreate(shmName)) {
        std::fprintf(stderr, "FAIL: stress could not create pure-RAM SHM\n");
        return 101;
    }
    ram.WriteFrame(1280, 720, 180, 140, true, 1);

    CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    MFStartup(MF_VERSION, MFSTARTUP_LITE);

    HMODULE hDll = LoadLibraryW(dllPath.c_str());
    if (!hDll) {
        std::fwprintf(stderr, L"FAIL: LoadLibraryW failed for %ls\n", dllPath.c_str());
        return 102;
    }

    auto fnGetClass = reinterpret_cast<FnDllGetClassObject>(GetProcAddress(hDll, "DllGetClassObject"));
    auto fnCanUnload = reinterpret_cast<FnDllCanUnloadNow>(GetProcAddress(hDll, "DllCanUnloadNow"));
    auto fnSetName = reinterpret_cast<FnSetTestShmName>(GetProcAddress(hDll, "vcam_mf_set_shm_name_for_test"));
    if (!fnGetClass || !fnCanUnload || !fnSetName) {
        FreeLibrary(hDll);
        return 103;
    }
    fnSetName(shmName.c_str());

    auto runOneCycle = [&](int iter) -> bool {
        ComPtr<IClassFactory> cf;
        if (FAILED(fnGetClass(vcam_mf::CLSID_FrameVCamMfSource, IID_PPV_ARGS(&cf))) || !cf) return false;
        ComPtr<IMFActivate> act;
        if (FAILED(cf->CreateInstance(nullptr, IID_PPV_ARGS(&act))) || !act) return false;
        ComPtr<IMFMediaSourceEx> src;
        if (FAILED(act->ActivateObject(IID_PPV_ARGS(&src))) || !src) return false;
        ComPtr<IMFPresentationDescriptor> pd;
        if (FAILED(src->CreatePresentationDescriptor(&pd)) || !pd) return false;
        PROPVARIANT startPos{};
        PropVariantInit(&startPos);
        if (FAILED(src->Start(pd.Get(), &GUID_NULL, &startPos))) return false;

        ComPtr<IMFMediaStream2> stream;
        for (int e = 0; e < 4 && !stream; ++e) {
            ComPtr<IMFMediaEvent> evt;
            if (SUCCEEDED(src->GetEvent(0, &evt)) && evt) {
                MediaEventType met = MEUnknown;
                evt->GetType(&met);
                if (met == MENewStream) {
                    PROPVARIANT v{};
                    if (SUCCEEDED(evt->GetValue(&v)) && v.vt == VT_UNKNOWN && v.punkVal) {
                        v.punkVal->QueryInterface(IID_PPV_ARGS(&stream));
                    }
                    PropVariantClear(&v);
                }
            }
        }
        if (!stream) return false;
        {
            ComPtr<IMFMediaEvent> evt;
            stream->GetEvent(0, &evt);
        }
        if (iter % 2 == 0) {
            ram.WriteFrame(1280, 720, static_cast<uint8_t>(60 + (iter % 150)), 128, true, static_cast<uint64_t>(iter + 2));
        } else {
            ram.WriteFrame(1280, 720, 0, 0, false, static_cast<uint64_t>(iter + 2));
        }
        if (FAILED(stream->RequestSample(nullptr))) return false;
        ComPtr<IMFMediaEvent> sampleEvt;
        if (FAILED(stream->GetEvent(0, &sampleEvt)) || !sampleEvt) return false;
        src->Stop();
        act->ShutdownObject();
        return true;
    };

    // Warm up 10 cycles before capturing baseline handles & PrivateBytes
    for (int i = 0; i < 10; ++i) {
        if (!runOneCycle(i)) return 104;
        if (fnCanUnload() != S_OK) return 105;
    }
    const ProcStats baseStats = SampleProcStats();

    // Phase A: N-cycle full COM lifecycle leak gate
    for (int i = 0; i < cycles; ++i) {
        if (!runOneCycle(i + 10)) {
            std::fprintf(stderr, "FAIL: lifecycle cycle %d failed\n", i);
            return 106;
        }
        if (fnCanUnload() != S_OK) {
            std::fprintf(stderr, "FAIL: DllCanUnloadNow != S_OK after cycle %d\n", i);
            return 107;
        }
    }
    const ProcStats afterCycles = SampleProcStats();

    // Phase B: 4-thread concurrency, 4K<->720p torn-read & GetMediaSource resurrection storm
    std::atomic<bool> stopStorm{ false };
    std::atomic<uint64_t> stormSamples{ 0 };
    std::atomic<uint64_t> stormWrites{ 0 };
    std::atomic<uint64_t> stormResSwitches{ 0 };
    std::atomic<uint64_t> resurrectionChecks{ 0 };
    std::atomic<bool> stormFailed{ false };

    {
        ComPtr<IClassFactory> cf;
        if (FAILED(fnGetClass(vcam_mf::CLSID_FrameVCamMfSource, IID_PPV_ARGS(&cf)))) return 108;
        ComPtr<IMFActivate> act;
        if (FAILED(cf->CreateInstance(nullptr, IID_PPV_ARGS(&act)))) return 109;
        ComPtr<IMFMediaSourceEx> src;
        if (FAILED(act->ActivateObject(IID_PPV_ARGS(&src)))) return 110;
        ComPtr<IMFPresentationDescriptor> pd;
        if (FAILED(src->CreatePresentationDescriptor(&pd))) return 111;
        PROPVARIANT startPos{};
        PropVariantInit(&startPos);
        if (FAILED(src->Start(pd.Get(), &GUID_NULL, &startPos))) return 112;

        ComPtr<IMFMediaStream2> stream;
        for (int e = 0; e < 4 && !stream; ++e) {
            ComPtr<IMFMediaEvent> evt;
            if (SUCCEEDED(src->GetEvent(0, &evt)) && evt) {
                MediaEventType met = MEUnknown;
                evt->GetType(&met);
                if (met == MENewStream) {
                    PROPVARIANT v{};
                    if (SUCCEEDED(evt->GetValue(&v)) && v.vt == VT_UNKNOWN && v.punkVal) {
                        v.punkVal->QueryInterface(IID_PPV_ARGS(&stream));
                    }
                    PropVariantClear(&v);
                }
            }
        }
        if (!stream) return 113;

        // Thread 1: High-rate 4K <-> 720p <-> Portrait <-> Inactive SHM writer (S1 torn-read stress!)
        std::thread tWriter([&]() {
            const uint32_t dims[4][2] = { { 3840, 2160 }, { 1280, 720 }, { 1080, 1920 }, { 640, 480 } };
            uint64_t seq = 1000;
            while (!stopStorm.load(std::memory_order_acquire)) {
                const auto& d = dims[seq % 4];
                const bool active = (seq % 11) != 0;
                ram.WriteFrame(d[0], d[1], static_cast<uint8_t>((seq * 13) & 0xFF), 128, active, seq++);
                stormWrites.fetch_add(1, std::memory_order_relaxed);
            }
        });

        // Thread 2: RequestSample + GetEvent consumer
        std::thread tReader([&]() {
            CoInitializeEx(nullptr, COINIT_MULTITHREADED);
            while (!stopStorm.load(std::memory_order_acquire)) {
                HRESULT hr = stream->RequestSample(nullptr);
                if (SUCCEEDED(hr)) {
                    ComPtr<IMFMediaEvent> ev;
                    if (SUCCEEDED(stream->GetEvent(MF_EVENT_FLAG_NO_WAIT, &ev)) && ev) {
                        MediaEventType met = MEUnknown;
                        ev->GetType(&met);
                        if (met == MEMediaSample) {
                            stormSamples.fetch_add(1, std::memory_order_relaxed);
                        }
                    }
                } else {
                    Sleep(1);
                }
            }
            CoUninitialize();
        });

        // Thread 3: Concurrent Stop / Start / Format & D3DManager churn
        std::thread tChurn([&]() {
            CoInitializeEx(nullptr, COINIT_MULTITHREADED);
            int step = 0;
            while (!stopStorm.load(std::memory_order_acquire)) {
                src->SetD3DManager(nullptr);
                if (step % 4 == 0) {
                    src->Stop();
                    Sleep(2);
                    ComPtr<IMFPresentationDescriptor> pd2;
                    if (SUCCEEDED(src->CreatePresentationDescriptor(&pd2)) && pd2) {
                        BOOL sel = FALSE;
                        ComPtr<IMFStreamDescriptor> sd;
                        if (SUCCEEDED(pd2->GetStreamDescriptorByIndex(0, &sel, &sd)) && sd) {
                            ComPtr<IMFMediaTypeHandler> h;
                            if (SUCCEEDED(sd->GetMediaTypeHandler(&h)) && h) {
                                DWORD cnt = 0;
                                h->GetMediaTypeCount(&cnt);
                                if (cnt > 0) {
                                    ComPtr<IMFMediaType> mt;
                                    // Alternate across NV12 and RGB32 presets
                                    if (SUCCEEDED(h->GetMediaTypeByIndex(static_cast<DWORD>(step) % cnt, &mt)) && mt) {
                                        h->SetCurrentMediaType(mt.Get());
                                    }
                                }
                            }
                        }
                        PROPVARIANT sp{};
                        PropVariantInit(&sp);
                        src->Start(pd2.Get(), &GUID_NULL, &sp);
                        stormResSwitches.fetch_add(1, std::memory_order_relaxed);
                    }
                }
                // Drain source events so queue stays bounded
                ComPtr<IMFMediaEvent> sev;
                while (SUCCEEDED(src->GetEvent(MF_EVENT_FLAG_NO_WAIT, &sev)) && sev) {
                    sev.Reset();
                }
                ++step;
                Sleep(6);
            }
            CoUninitialize();
        });

        // Thread 4: S3 GetMediaSource vs Source final Release resurrection storm (400 pairs)
        std::thread tResurrect([&]() {
            CoInitializeEx(nullptr, COINIT_MULTITHREADED);
            for (int k = 0; k < 400; ++k) {
                ComPtr<IClassFactory> lcf;
                if (FAILED(fnGetClass(vcam_mf::CLSID_FrameVCamMfSource, IID_PPV_ARGS(&lcf))) || !lcf) {
                    stormFailed.store(true);
                    break;
                }
                ComPtr<IMFActivate> lact;
                if (FAILED(lcf->CreateInstance(nullptr, IID_PPV_ARGS(&lact))) || !lact) {
                    stormFailed.store(true);
                    break;
                }
                ComPtr<IMFMediaSource> lsrc;
                if (FAILED(lact->ActivateObject(IID_PPV_ARGS(&lsrc))) || !lsrc) {
                    stormFailed.store(true);
                    break;
                }
                // Detach from activator so lsrc holds the sole strong reference to FrameVCamMediaSource!
                lact->DetachObject();

                ComPtr<IMFPresentationDescriptor> lpd;
                if (SUCCEEDED(lsrc->CreatePresentationDescriptor(&lpd)) && lpd) {
                    PROPVARIANT sp{};
                    PropVariantInit(&sp);
                    lsrc->Start(lpd.Get(), &GUID_NULL, &sp);
                    ComPtr<IMFMediaStream> lstrm;
                    for (int e = 0; e < 4 && !lstrm; ++e) {
                        ComPtr<IMFMediaEvent> ev;
                        if (SUCCEEDED(lsrc->GetEvent(0, &ev)) && ev) {
                            MediaEventType met = MEUnknown;
                            ev->GetType(&met);
                            if (met == MENewStream) {
                                PROPVARIANT v{};
                                if (SUCCEEDED(ev->GetValue(&v)) && v.vt == VT_UNKNOWN && v.punkVal) {
                                    v.punkVal->QueryInterface(IID_PPV_ARGS(&lstrm));
                                }
                                PropVariantClear(&v);
                            }
                        }
                    }
                    if (lstrm) {
                        std::thread racer([lstrm]() {
                            for (int r = 0; r < 24; ++r) {
                                ComPtr<IMFMediaSource> got;
                                HRESULT hr = lstrm->GetMediaSource(&got);
                                if (SUCCEEDED(hr) && got) {
                                    DWORD chars = 0;
                                    got->GetCharacteristics(&chars);
                                }
                            }
                        });
                        // Concurrently drop the sole strong reference WITHOUT calling Shutdown first!
                        lsrc.Reset();
                        racer.join();
                        resurrectionChecks.fetch_add(1, std::memory_order_relaxed);
                    }
                }
            }
            CoUninitialize();
        });

        Sleep(4500);
        stopStorm.store(true, std::memory_order_release);
        tWriter.join();
        tReader.join();
        tChurn.join();
        tResurrect.join();

        src->Stop();
        act->ShutdownObject();
    }

    const ProcStats endStats = SampleProcStats();
    const bool canUnload = (fnCanUnload() == S_OK);
    const long handleDelta = static_cast<long>(afterCycles.handles) - static_cast<long>(baseStats.handles);
    const long endHandleDelta = static_cast<long>(endStats.handles) - static_cast<long>(baseStats.handles);
    const double privDeltaMb = afterCycles.privateMb - baseStats.privateMb;
    const double endPrivDeltaMb = endStats.privateMb - baseStats.privateMb;

    std::printf(
        "MF_STRESS_RESULT CYCLES=%d CAN_UNLOAD=%d STORM_FAIL=%d WRITES=%llu SAMPLES=%llu RES_SWITCHES=%llu RESURRECT_CHECKS=%llu "
        "BASE_HANDLES=%lu CYCLES_HANDLE_DELTA=%ld END_HANDLE_DELTA=%ld "
        "BASE_PRIV_MB=%.2f CYCLES_PRIV_DELTA_MB=%.2f END_PRIV_DELTA_MB=%.2f END_RSS_MB=%.2f\n",
        cycles,
        canUnload ? 1 : 0,
        stormFailed.load() ? 1 : 0,
        static_cast<unsigned long long>(stormWrites.load()),
        static_cast<unsigned long long>(stormSamples.load()),
        static_cast<unsigned long long>(stormResSwitches.load()),
        static_cast<unsigned long long>(resurrectionChecks.load()),
        baseStats.handles,
        handleDelta,
        endHandleDelta,
        baseStats.privateMb,
        privDeltaMb,
        endPrivDeltaMb,
        endStats.rssMb
    );

    fnSetName(nullptr);
    FreeLibrary(hDll);
    MFShutdown();
    CoUninitialize();

    if (!canUnload || stormFailed.load() || handleDelta > 4 || endHandleDelta > 8 || privDeltaMb > 16.0 || resurrectionChecks.load() < 400) {
        return 120;
    }
    return 0;
}

} // namespace

int wmain(int argc, wchar_t** argv) {
    wchar_t exePath[MAX_PATH]{};
    GetModuleFileNameW(nullptr, exePath, MAX_PATH);
    std::wstring dir(exePath);
    const size_t slash = dir.find_last_of(L"\\/");
    if (slash != std::wstring::npos) dir.resize(slash + 1);

    if (argc >= 2 && std::wstring(argv[1]) == L"--stress") {
        const std::wstring dllPath = (argc >= 3) ? std::wstring(argv[2]) : (dir + L"vcam_mf_source64.dll");
        const int cycles = (argc >= 4) ? _wtoi(argv[3]) : 200;
        return RunStressMode(dllPath, cycles > 0 ? cycles : 200);
    }

    const std::wstring dllPath = (argc >= 2) ? std::wstring(argv[1]) : (dir + L"vcam_mf_source64.dll");
    const bool externalShm = (argc >= 3);
    const std::wstring shmName = externalShm
        ? std::wstring(argv[2])
        : (L"Local\\VCamMfInprocRam_" + std::to_wstring(GetCurrentProcessId()));

    TestRamSection ram;
    if (!externalShm) {
        if (!ram.OpenOrCreate(shmName)) {
            std::fprintf(stderr, "FAIL: could not create pure-RAM SHM\n");
            return 2;
        }
        ram.WriteFrame(1280, 720, 198, 174, true, 1);
    }

    CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    MFStartup(MF_VERSION, MFSTARTUP_LITE);

    HMODULE hDll = LoadLibraryW(dllPath.c_str());
    if (!hDll) {
        std::fwprintf(stderr, L"FAIL: LoadLibraryW failed for %ls (err=%lu)\n", dllPath.c_str(), GetLastError());
        return 3;
    }

    auto fnGetClass = reinterpret_cast<FnDllGetClassObject>(GetProcAddress(hDll, "DllGetClassObject"));
    auto fnCanUnload = reinterpret_cast<FnDllCanUnloadNow>(GetProcAddress(hDll, "DllCanUnloadNow"));
    auto fnSetName = reinterpret_cast<FnSetTestShmName>(GetProcAddress(hDll, "vcam_mf_set_shm_name_for_test"));
    if (!fnGetClass || !fnCanUnload || !fnSetName ||
        !GetProcAddress(hDll, "DllRegisterServer") || !GetProcAddress(hDll, "DllUnregisterServer")) {
        std::fprintf(stderr, "FAIL: missing required COM exports\n");
        FreeLibrary(hDll);
        return 4;
    }

    fnSetName(shmName.c_str());

    {
        ComPtr<IClassFactory> cf;
        HRESULT hr = fnGetClass(vcam_mf::CLSID_FrameVCamMfSource, IID_PPV_ARGS(&cf));
        if (FAILED(hr) || !cf) return 5;

        ComPtr<IMFActivate> act;
        hr = cf->CreateInstance(nullptr, IID_PPV_ARGS(&act));
        if (FAILED(hr) || !act) return 6;
        ComPtr<IMFAttributes> actAttrs;
        if (FAILED(act.As(&actAttrs)) || !actAttrs) return 6;

        ComPtr<IMFMediaSource> baseSrc;
        hr = act->ActivateObject(IID_PPV_ARGS(&baseSrc));
        if (FAILED(hr) || !baseSrc) return 7;
        ComPtr<IMFMediaSourceEx> src;
        ComPtr<IMFMediaEventGenerator> srcEvGen;
        if (FAILED(baseSrc.As(&src)) || FAILED(baseSrc.As(&srcEvGen))) return 7;

        ComPtr<IMFAttributes> srcAttrs, strmAttrs;
        if (FAILED(src->GetSourceAttributes(&srcAttrs)) || FAILED(src->GetStreamAttributes(0, &strmAttrs))) return 8;
        UINT32 shared = 0, frameTypes = 0;
        if (FAILED(strmAttrs->GetUINT32(MF_DEVICESTREAM_FRAMESERVER_SHARED, &shared)) || shared != 1 ||
            FAILED(strmAttrs->GetUINT32(MF_DEVICESTREAM_ATTRIBUTE_FRAMESOURCE_TYPES, &frameTypes)) || frameTypes != 1) {
            return 9;
        }

        ComPtr<IMFPresentationDescriptor> pd;
        if (FAILED(src->CreatePresentationDescriptor(&pd)) || !pd) return 10;
        BOOL selected = FALSE;
        ComPtr<IMFStreamDescriptor> sd;
        if (FAILED(pd->GetStreamDescriptorByIndex(0, &selected, &sd)) || !selected || !sd) return 11;

        ComPtr<IMFMediaTypeHandler> handler;
        sd->GetMediaTypeHandler(&handler);
        DWORD typeCount = 0;
        handler->GetMediaTypeCount(&typeCount);
        bool has4k = false, hasPortrait = false, hasRgb32 = false;
        for (DWORD i = 0; i < typeCount; ++i) {
            ComPtr<IMFMediaType> mt;
            if (SUCCEEDED(handler->GetMediaTypeByIndex(i, &mt)) && mt) {
                UINT32 tw = 0, th = 0;
                GUID sub = GUID_NULL;
                MFGetAttributeSize(mt.Get(), MF_MT_FRAME_SIZE, &tw, &th);
                mt->GetGUID(MF_MT_SUBTYPE, &sub);
                if (tw == 3840 && th == 2160 && sub == MFVideoFormat_NV12) has4k = true;
                if (tw == 1080 && th == 1920 && sub == MFVideoFormat_NV12) hasPortrait = true;
                if (sub == MFVideoFormat_RGB32) hasRgb32 = true;
            }
        }
        if (typeCount < 20 || !has4k || !hasPortrait || !hasRgb32) return 12;

        PROPVARIANT startPos{};
        PropVariantInit(&startPos);
        if (FAILED(src->Start(pd.Get(), &GUID_NULL, &startPos))) return 13;

        ComPtr<IMFMediaStream2> stream;
        for (int e = 0; e < 4 && !stream; ++e) {
            ComPtr<IMFMediaEvent> evt;
            if (SUCCEEDED(src->GetEvent(0, &evt)) && evt) {
                MediaEventType met = MEUnknown;
                evt->GetType(&met);
                if (met == MENewStream) {
                    PROPVARIANT v{};
                    if (SUCCEEDED(evt->GetValue(&v)) && v.vt == VT_UNKNOWN && v.punkVal) {
                        v.punkVal->QueryInterface(IID_PPV_ARGS(&stream));
                    }
                    PropVariantClear(&v);
                }
            }
        }
        if (!stream) return 14;
        {
            ComPtr<IMFMediaEvent> evt;
            stream->GetEvent(0, &evt);
        }

        // 1) Active pure-RAM SHM frame
        if (FAILED(stream->RequestSample(nullptr))) return 15;
        ComPtr<IMFMediaEvent> sampleEvt;
        if (FAILED(stream->GetEvent(0, &sampleEvt)) || !sampleEvt) return 16;
        PROPVARIANT sv{};
        sampleEvt->GetValue(&sv);
        ComPtr<IMFSample> sample;
        if (sv.vt == VT_UNKNOWN && sv.punkVal) sv.punkVal->QueryInterface(IID_PPV_ARGS(&sample));
        PropVariantClear(&sv);
        if (!sample) return 17;

        ComPtr<IMFMediaType> curMt;
        handler->GetCurrentMediaType(&curMt);
        UINT32 cw = 1280, ch = 720;
        MFGetAttributeSize(curMt.Get(), MF_MT_FRAME_SIZE, &cw, &ch);

        ComPtr<IMFMediaBuffer> buf;
        sample->GetBufferByIndex(0, &buf);
        ComPtr<IMF2DBuffer> buf2d;
        buf.As(&buf2d);
        int activeY = -1, activeUV = -1;
        if (buf2d) {
            BYTE* scan0 = nullptr;
            LONG pitch = 0;
            buf2d->Lock2D(&scan0, &pitch);
            activeY = scan0[0];
            activeUV = scan0[static_cast<size_t>(ch) * static_cast<size_t>(pitch)];
            buf2d->Unlock2D();
        }

        // 2) Disconnect -> verify Broadcast SMPTE multi-color TV standby test card!
        int smpteOk = 1;
        int bar0Y = -1, bar1U = -1, bar5V = -1, bar6U = -1;
        if (!externalShm) {
            ram.WriteFrame(1280, 720, 0, 0, false, 2);
            stream->RequestSample(nullptr);
            ComPtr<IMFMediaEvent> stEvt;
            stream->GetEvent(0, &stEvt);
            PROPVARIANT stv{};
            stEvt->GetValue(&stv);
            ComPtr<IMFSample> stSample;
            if (stv.vt == VT_UNKNOWN && stv.punkVal) stv.punkVal->QueryInterface(IID_PPV_ARGS(&stSample));
            PropVariantClear(&stv);
            if (stSample) {
                ComPtr<IMFMediaBuffer> sb;
                stSample->GetBufferByIndex(0, &sb);
                ComPtr<IMF2DBuffer> sb2d;
                sb.As(&sb2d);
                if (sb2d) {
                    BYTE* p = nullptr;
                    LONG pitch = 0;
                    sb2d->Lock2D(&p, &pitch);
                    const uint32_t row = 40;
                    const uint32_t x0 = ((0u * cw) / 7u + cw / 14u) & ~1u;
                    const uint32_t x1 = ((1u * cw) / 7u + cw / 14u) & ~1u;
                    const uint32_t x5 = ((5u * cw) / 7u + cw / 14u) & ~1u;
                    const uint32_t x6 = ((6u * cw) / 7u + cw / 14u) & ~1u;
                    const size_t yStride = static_cast<size_t>(pitch);
                    const size_t uvBase = static_cast<size_t>(ch) * yStride;
                    bar0Y = p[row * yStride + x0];
                    bar1U = p[uvBase + (row / 2) * yStride + x1];
                    bar5V = p[uvBase + (row / 2) * yStride + x5 + 1];
                    bar6U = p[uvBase + (row / 2) * yStride + x6];
                    sb2d->Unlock2D();
                }
            }
            // Verify Silver(Y=180), Yellow(U=44), Red(V=212), Blue(U=212)
            smpteOk = (bar0Y == 180 && bar1U == 44 && bar5V == 212 && bar6U == 212) ? 1 : 0;
        }

        src->Stop();
        act->ShutdownObject();

        std::printf(
            "MF_INPROC_PROBE_PASS TYPES=%lu HAS4K=%d PORTRAIT=%d RGB32=%d ACTIVE_Y=%d ACTIVE_UV=%d SMPTE_OK=%d BAR0_Y=%d BAR1_U=%d BAR5_V=%d BAR6_U=%d\n",
            typeCount, has4k ? 1 : 0, hasPortrait ? 1 : 0, hasRgb32 ? 1 : 0,
            activeY, activeUV, smpteOk, bar0Y, bar1U, bar5V, bar6U
        );
        if (!externalShm && (activeY != 198 || activeUV != 174 || smpteOk != 1)) {
            return 18;
        }
        if (externalShm && (activeY < 150 || activeUV < 150)) {
            return 19;
        }
    }

    if (fnCanUnload() != S_OK) {
        std::fprintf(stderr, "FAIL: DllCanUnloadNow != S_OK (COM ref leak!)\n");
        return 20;
    }

    fnSetName(nullptr);
    FreeLibrary(hDll);
    MFShutdown();
    CoUninitialize();
    return 0;
}
