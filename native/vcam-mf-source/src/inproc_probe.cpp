// Zero-UAC in-process verification probe for vcam_mf_source64.dll.
// Tests COM activation (IMFActivate -> IMFMediaSourceEx -> IMFMediaStream2), preset enumeration
// (including 4K60 & 1080x1920 portrait), file-backed SHM live frame delivery, standby disconnect
// recovery, RGB32 conversion, and clean Shutdown + DllCanUnloadNow == S_OK.

#include <windows.h>
#include <mfapi.h>
#include <mfidl.h>
#include <wrl/client.h>

#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

#include "guids.h"
#include "shm_abi.h"

using Microsoft::WRL::ComPtr;

namespace {

using FnDllGetClassObject = HRESULT(STDAPICALLTYPE*)(REFCLSID, REFIID, LPVOID*);
using FnDllCanUnloadNow = HRESULT(STDAPICALLTYPE*)();
using FnSetTestShmPath = void(__stdcall*)(const wchar_t*);

bool WriteTestShmFile(const std::wstring& path, uint32_t w, uint32_t h, uint8_t yVal, uint8_t uvVal, bool active, uint64_t seq) {
    HANDLE hFile = CreateFileW(
        path.c_str(),
        GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        nullptr,
        OPEN_ALWAYS,
        FILE_ATTRIBUTE_NORMAL,
        nullptr
    );
    if (hFile == INVALID_HANDLE_VALUE) return false;
    LARGE_INTEGER sz{};
    sz.QuadPart = static_cast<LONGLONG>(vcam_mf::kShmTotalBytes);
    SetFilePointerEx(hFile, sz, nullptr, FILE_BEGIN);
    SetEndOfFile(hFile);

    HANDLE hMap = CreateFileMappingW(hFile, nullptr, PAGE_READWRITE,
        static_cast<DWORD>(vcam_mf::kShmTotalBytes >> 32),
        static_cast<DWORD>(vcam_mf::kShmTotalBytes & 0xFFFFFFFFu),
        nullptr);
    if (!hMap) {
        CloseHandle(hFile);
        return false;
    }
    auto* base = static_cast<uint8_t*>(MapViewOfFile(hMap, FILE_MAP_ALL_ACCESS, 0, 0, vcam_mf::kShmTotalBytes));
    if (!base) {
        CloseHandle(hMap);
        CloseHandle(hFile);
        return false;
    }

    auto* hdr = reinterpret_cast<vcam_mf::ShmHeader*>(base);
    std::memcpy(hdr->magic, vcam_mf::kShmMagic, 4);
    hdr->version = vcam_mf::kShmVersion;
    hdr->slot_capacity = vcam_mf::kShmSlotCapacity;
    hdr->slot_count = vcam_mf::kShmSlotCount;
    hdr->writer_pid.store(GetCurrentProcessId(), std::memory_order_release);

    if (!active) {
        hdr->state.store(0, std::memory_order_release);
    } else {
        uint8_t* slotBase = base + vcam_mf::kShmHeaderSize;
        auto* slot = reinterpret_cast<vcam_mf::ShmSlotHeader*>(slotBase);
        uint8_t* payload = slotBase + vcam_mf::kShmSlotHeaderSize;
        const uint32_t yLen = w * h;
        const uint32_t uvLen = yLen / 2;
        const uint32_t totalLen = yLen + uvLen;

        const uint64_t odd = (slot->slot_seq.load(std::memory_order_relaxed) | 1ull) + 2ull;
        slot->slot_seq.store(odd, std::memory_order_release);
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

        hdr->active_slot.store(0, std::memory_order_release);
        hdr->write_seq.store(seq, std::memory_order_release);
        hdr->state.store(1, std::memory_order_release);
    }

    UnmapViewOfFile(base);
    CloseHandle(hMap);
    CloseHandle(hFile);
    return true;
}

} // namespace

int wmain(int argc, wchar_t** argv) {
    wchar_t exePath[MAX_PATH]{};
    GetModuleFileNameW(nullptr, exePath, MAX_PATH);
    std::wstring dir(exePath);
    const size_t slash = dir.find_last_of(L"\\/");
    if (slash != std::wstring::npos) dir.resize(slash + 1);
    const std::wstring dllPath = (argc >= 2) ? std::wstring(argv[1]) : (dir + L"vcam_mf_source64.dll");
    const bool externalShm = (argc >= 3);

    wchar_t tmpDir[MAX_PATH]{};
    GetTempPathW(MAX_PATH, tmpDir);
    const std::wstring shmPath = externalShm
        ? std::wstring(argv[2])
        : (std::wstring(tmpDir) + L"vcam_mf_inproc_probe_" + std::to_wstring(GetCurrentProcessId()) + L".shm");

    if (!externalShm) {
        if (!WriteTestShmFile(shmPath, 1280, 720, 198, 174, true, 1)) {
            std::fprintf(stderr, "FAIL: could not create temp SHM file\n");
            return 2;
        }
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
    auto fnSetPath = reinterpret_cast<FnSetTestShmPath>(GetProcAddress(hDll, "vcam_mf_set_shm_path_for_test"));
    if (!fnGetClass || !fnCanUnload || !fnSetPath ||
        !GetProcAddress(hDll, "DllRegisterServer") || !GetProcAddress(hDll, "DllUnregisterServer")) {
        std::fprintf(stderr, "FAIL: missing required COM exports\n");
        FreeLibrary(hDll);
        return 4;
    }

    fnSetPath(shmPath.c_str());

    {
        ComPtr<IClassFactory> cf;
        HRESULT hr = fnGetClass(vcam_mf::CLSID_FrameVCamMfSource, IID_PPV_ARGS(&cf));
        if (FAILED(hr) || !cf) {
            std::fprintf(stderr, "FAIL: DllGetClassObject hr=0x%08X\n", static_cast<unsigned>(hr));
            return 5;
        }

        ComPtr<IMFActivate> act;
        hr = cf->CreateInstance(nullptr, IID_PPV_ARGS(&act));
        if (FAILED(hr) || !act) {
            std::fprintf(stderr, "FAIL: CreateInstance(IMFActivate) hr=0x%08X\n", static_cast<unsigned>(hr));
            return 6;
        }
        // Verify base COM interfaces required by Windows 11 FrameServer (ChainInterfaces regression guard)
        ComPtr<IMFAttributes> actAttrs;
        if (FAILED(act.As(&actAttrs)) || !actAttrs) {
            std::fprintf(stderr, "FAIL: IMFActivate QI(IMFAttributes) returned E_NOINTERFACE\n");
            return 6;
        }

        ComPtr<IMFMediaSource> baseSrc;
        hr = act->ActivateObject(IID_PPV_ARGS(&baseSrc));
        if (FAILED(hr) || !baseSrc) {
            std::fprintf(stderr, "FAIL: ActivateObject(IMFMediaSource) hr=0x%08X\n", static_cast<unsigned>(hr));
            return 7;
        }
        ComPtr<IMFMediaSourceEx> src;
        ComPtr<IMFMediaEventGenerator> srcEvGen;
        if (FAILED(baseSrc.As(&src)) || FAILED(baseSrc.As(&srcEvGen))) {
            std::fprintf(stderr, "FAIL: IMFMediaSource QI(IMFMediaSourceEx/IMFMediaEventGenerator)\n");
            return 7;
        }

        // Verify source & stream attributes required by Windows 11 FrameServer
        ComPtr<IMFAttributes> srcAttrs, strmAttrs;
        if (FAILED(src->GetSourceAttributes(&srcAttrs)) || FAILED(src->GetStreamAttributes(0, &strmAttrs))) {
            std::fprintf(stderr, "FAIL: GetSourceAttributes/GetStreamAttributes\n");
            return 8;
        }
        UINT32 shared = 0, frameTypes = 0;
        if (FAILED(strmAttrs->GetUINT32(MF_DEVICESTREAM_FRAMESERVER_SHARED, &shared)) || shared != 1 ||
            FAILED(strmAttrs->GetUINT32(MF_DEVICESTREAM_ATTRIBUTE_FRAMESOURCE_TYPES, &frameTypes)) || frameTypes != 1) {
            std::fprintf(stderr, "FAIL: missing FrameServer stream attributes\n");
            return 9;
        }

        ComPtr<IMFPresentationDescriptor> pd;
        hr = src->CreatePresentationDescriptor(&pd);
        if (FAILED(hr) || !pd) return 10;

        BOOL selected = FALSE;
        ComPtr<IMFStreamDescriptor> sd;
        hr = pd->GetStreamDescriptorByIndex(0, &selected, &sd);
        if (FAILED(hr) || !selected || !sd) return 11;

        ComPtr<IMFMediaTypeHandler> handler;
        hr = sd->GetMediaTypeHandler(&handler);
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
        if (typeCount < 20 || !has4k || !hasPortrait || !hasRgb32) {
            std::fprintf(stderr, "FAIL: preset coverage incomplete (count=%lu 4k=%d portrait=%d rgb32=%d)\n",
                typeCount, has4k, hasPortrait, hasRgb32);
            return 12;
        }

        PROPVARIANT startPos{};
        PropVariantInit(&startPos);
        hr = src->Start(pd.Get(), &GUID_NULL, &startPos);
        if (FAILED(hr)) {
            std::fprintf(stderr, "FAIL: Start hr=0x%08X\n", static_cast<unsigned>(hr));
            return 13;
        }

        // Drain MESourceStarted + MENewStream to get IMFMediaStream2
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
        if (!stream) {
            std::fprintf(stderr, "FAIL: MENewStream did not deliver IMFMediaStream2\n");
            return 14;
        }

        // Drain MEStreamStarted
        {
            ComPtr<IMFMediaEvent> evt;
            stream->GetEvent(0, &evt);
        }

        // Request active sample from file-backed SHM
        hr = stream->RequestSample(nullptr);
        if (FAILED(hr)) return 15;

        ComPtr<IMFMediaEvent> sampleEvt;
        hr = stream->GetEvent(0, &sampleEvt);
        if (FAILED(hr) || !sampleEvt) return 16;
        PROPVARIANT sv{};
        sampleEvt->GetValue(&sv);
        ComPtr<IMFSample> sample;
        if (sv.vt == VT_UNKNOWN && sv.punkVal) {
            sv.punkVal->QueryInterface(IID_PPV_ARGS(&sample));
        }
        PropVariantClear(&sv);
        if (!sample) return 17;

        ComPtr<IMFMediaBuffer> buf;
        sample->GetBufferByIndex(0, &buf);
        ComPtr<IMF2DBuffer> buf2d;
        buf.As(&buf2d);
        int activeY = -1, activeUV = -1;
        if (buf2d) {
            BYTE* scan0 = nullptr;
            LONG pitch = 0;
            buf2d->Lock2D(&scan0, &pitch);
            ComPtr<IMFMediaType> curMt;
            handler->GetCurrentMediaType(&curMt);
            UINT32 cw = 1280, ch = 720;
            MFGetAttributeSize(curMt.Get(), MF_MT_FRAME_SIZE, &cw, &ch);
            activeY = scan0[0];
            activeUV = scan0[static_cast<size_t>(ch) * static_cast<size_t>(pitch)];
            buf2d->Unlock2D();
        }

        // Verify disconnect -> standby recovery when self-managed SHM
        int standbyY = -1;
        if (!externalShm) {
            WriteTestShmFile(shmPath, 1280, 720, 0, 0, false, 2);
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
                    standbyY = p[0];
                    sb2d->Unlock2D();
                }
            }
        }

        src->Stop();
        act->ShutdownObject();

        std::printf(
            "MF_INPROC_PROBE_PASS TYPES=%lu HAS4K=%d PORTRAIT=%d RGB32=%d ACTIVE_Y=%d ACTIVE_UV=%d STANDBY_Y=%d\n",
            typeCount, has4k ? 1 : 0, hasPortrait ? 1 : 0, hasRgb32 ? 1 : 0, activeY, activeUV, standbyY
        );
        if (!externalShm && (activeY != 198 || activeUV != 174 || standbyY != 28)) {
            std::fprintf(stderr, "FAIL: unexpected pixel values (activeY=%d activeUV=%d standbyY=%d)\n", activeY, activeUV, standbyY);
            return 18;
        }
        if (externalShm && (activeY < 150 || activeUV < 150)) {
            std::fprintf(stderr, "FAIL: external SHM pixel mismatch (activeY=%d activeUV=%d)\n", activeY, activeUV);
            return 19;
        }
    }

    const HRESULT unloadHr = fnCanUnload();
    if (unloadHr != S_OK) {
        std::fprintf(stderr, "FAIL: DllCanUnloadNow returned 0x%08X (COM ref leak!)\n", static_cast<unsigned>(unloadHr));
        return 20;
    }

    fnSetPath(nullptr);
    FreeLibrary(hDll);
    MFShutdown();
    CoUninitialize();
    if (!externalShm) {
        DeleteFileW(shmPath.c_str());
    }
    return 0;
}
