// Standalone L2 System-lifetime lifecycle CLI & live FrameServer probe for FrameVCam (MF).
// Dynamically loads mfsensorgroup.dll so it runs safely on Windows 10 as well as Windows 11.

#include <windows.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mfreadwrite.h>
#include <mfvirtualcamera.h>
#include <wrl/client.h>

#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

#include "guids.h"

using Microsoft::WRL::ComPtr;

namespace {

using FnMFCreateVirtualCamera = HRESULT(STDAPICALLTYPE*)(
    MFVirtualCameraType,
    MFVirtualCameraLifetime,
    MFVirtualCameraAccess,
    LPCWSTR,
    LPCWSTR,
    const GUID*,
    ULONG,
    IMFVirtualCamera**
);

FnMFCreateVirtualCamera LoadMfCreateVirtualCamera(HMODULE& outMod) {
    outMod = LoadLibraryW(L"mfsensorgroup.dll");
    if (!outMod) {
        return nullptr;
    }
    return reinterpret_cast<FnMFCreateVirtualCamera>(GetProcAddress(outMod, "MFCreateVirtualCamera"));
}

int CmdSupported() {
    HMODULE mod = nullptr;
    auto fn = LoadMfCreateVirtualCamera(mod);
    const bool ok = (fn != nullptr);
    if (mod) FreeLibrary(mod);
    std::printf("MF_SUPPORTED=%d\n", ok ? 1 : 0);
    return ok ? 0 : 1;
}

int CmdRegister(bool isRegister, bool sessionMode = false) {
    HMODULE mod = nullptr;
    auto fnCreate = LoadMfCreateVirtualCamera(mod);
    if (!fnCreate) {
        std::fprintf(stderr, "ERROR: mfsensorgroup.dll!MFCreateVirtualCamera not available (requires Windows 11 22000+).\n");
        return 2;
    }

    HRESULT hr = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    const bool comInit = SUCCEEDED(hr);
    hr = MFStartup(MF_VERSION, MFSTARTUP_FULL);
    if (FAILED(hr)) {
        std::fprintf(stderr, "ERROR: MFStartup failed hr=0x%08X\n", static_cast<unsigned>(hr));
        if (comInit) CoUninitialize();
        FreeLibrary(mod);
        return 3;
    }

    int rc = 0;
    {
        ComPtr<IMFVirtualCamera> vcam;
        const MFVirtualCameraLifetime lifetime =
            sessionMode ? MFVirtualCameraLifetime_Session : MFVirtualCameraLifetime_System;
        const MFVirtualCameraAccess access =
            sessionMode ? MFVirtualCameraAccess_CurrentUser : MFVirtualCameraAccess_AllUsers;

        hr = fnCreate(
            MFVirtualCameraType_SoftwareCameraSource,
            lifetime,
            access,
            vcam_mf::kFriendlyName,
            vcam_mf::kClsidString,
            nullptr,
            0,
            &vcam
        );
        if (FAILED(hr) || !vcam) {
            std::fprintf(stderr, "ERROR: MFCreateVirtualCamera failed hr=0x%08X\n", static_cast<unsigned>(hr));
            rc = static_cast<int>(hr);
        } else if (isRegister) {
            hr = vcam->Start(nullptr);
            if (FAILED(hr)) {
                std::fprintf(stderr, "ERROR: IMFVirtualCamera::Start failed hr=0x%08X\n", static_cast<unsigned>(hr));
                rc = static_cast<int>(hr);
            } else {
                LPWSTR symLink = nullptr;
                UINT32 symLen = 0;
                if (SUCCEEDED(vcam->GetAllocatedString(MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE_VIDCAP_SYMBOLIC_LINK, &symLink, &symLen)) && symLink) {
                    std::wprintf(L"REGISTERED_SYMLINK=%ls\n", symLink);
                    CoTaskMemFree(symLink);
                } else {
                    std::printf("REGISTERED_OK=1\n");
                }
            }
            // Release COM object BEFORE MFShutdown / CoUninitialize / FreeLibrary!
            vcam->Shutdown();
        } else {
            hr = vcam->Remove();
            if (FAILED(hr)) {
                std::fprintf(stderr, "ERROR: IMFVirtualCamera::Remove failed hr=0x%08X\n", static_cast<unsigned>(hr));
                rc = static_cast<int>(hr);
            } else {
                std::printf("UNREGISTERED_OK=1\n");
            }
            vcam->Shutdown();
        }
        vcam.Reset();
    }

    MFShutdown();
    if (comInit) CoUninitialize();
    FreeLibrary(mod);
    return rc;
}

int CmdStatus() {
    HRESULT hr = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    const bool comInit = SUCCEEDED(hr);
    hr = MFStartup(MF_VERSION, MFSTARTUP_LITE);
    if (FAILED(hr)) {
        if (comInit) CoUninitialize();
        return 3;
    }

    ComPtr<IMFAttributes> attrs;
    MFCreateAttributes(&attrs, 1);
    attrs->SetGUID(MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE, MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE_VIDCAP_GUID);

    IMFActivate** devices = nullptr;
    UINT32 count = 0;
    hr = MFEnumDeviceSources(attrs.Get(), &devices, &count);
    bool found = false;
    if (SUCCEEDED(hr) && devices) {
        for (UINT32 i = 0; i < count; ++i) {
            LPWSTR name = nullptr;
            UINT32 len = 0;
            if (SUCCEEDED(devices[i]->GetAllocatedString(MF_DEVSOURCE_ATTRIBUTE_FRIENDLY_NAME, &name, &len)) && name) {
                if (wcsstr(name, vcam_mf::kFriendlyName) != nullptr) {
                    std::wprintf(L"FOUND_MF_DEVICE=%ls\n", name);
                    found = true;
                }
                CoTaskMemFree(name);
            }
            devices[i]->Release();
        }
        CoTaskMemFree(devices);
    }

    MFShutdown();
    if (comInit) CoUninitialize();
    if (!found) {
        std::printf("FOUND_MF_DEVICE=NONE\n");
        return 1;
    }
    return 0;
}

int CmdProbeLive(const wchar_t* matchName, int wantFrames) {
    HRESULT hr = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    const bool comInit = SUCCEEDED(hr);
    hr = MFStartup(MF_VERSION, MFSTARTUP_FULL);
    if (FAILED(hr)) {
        if (comInit) CoUninitialize();
        return 3;
    }

    ComPtr<IMFAttributes> attrs;
    MFCreateAttributes(&attrs, 1);
    attrs->SetGUID(MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE, MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE_VIDCAP_GUID);

    IMFActivate** devices = nullptr;
    UINT32 count = 0;
    hr = MFEnumDeviceSources(attrs.Get(), &devices, &count);
    ComPtr<IMFActivate> target;
    std::wstring foundName;
    if (SUCCEEDED(hr) && devices) {
        for (UINT32 i = 0; i < count; ++i) {
            LPWSTR name = nullptr;
            UINT32 len = 0;
            if (SUCCEEDED(devices[i]->GetAllocatedString(MF_DEVSOURCE_ATTRIBUTE_FRIENDLY_NAME, &name, &len)) && name) {
                if (!target && wcsstr(name, matchName) != nullptr) {
                    target = devices[i];
                    foundName = name;
                }
                CoTaskMemFree(name);
            }
            devices[i]->Release();
        }
        CoTaskMemFree(devices);
    }

    if (!target) {
        std::fwprintf(stderr, L"ERROR: MF device matching '%ls' not found.\n", matchName);
        MFShutdown();
        if (comInit) CoUninitialize();
        return 4;
    }

    ComPtr<IMFMediaSource> src;
    hr = target->ActivateObject(IID_PPV_ARGS(&src));
    if (FAILED(hr) || !src) {
        std::fprintf(stderr, "ERROR: ActivateObject failed hr=0x%08X\n", static_cast<unsigned>(hr));
        MFShutdown();
        if (comInit) CoUninitialize();
        return 5;
    }

    // Dynamically load mfreadwrite.dll to avoid adding mfreadwrite.lib dependency
    HMODULE hRw = LoadLibraryW(L"mfreadwrite.dll");
    using FnCreateReader = HRESULT(STDAPICALLTYPE*)(IMFMediaSource*, IMFAttributes*, IMFSourceReader**);
    auto fnReader = hRw ? reinterpret_cast<FnCreateReader>(GetProcAddress(hRw, "MFCreateSourceReaderFromMediaSource")) : nullptr;
    if (!fnReader) {
        std::fprintf(stderr, "ERROR: mfreadwrite.dll unavailable\n");
        src->Shutdown();
        MFShutdown();
        if (comInit) CoUninitialize();
        return 6;
    }

    ComPtr<IMFSourceReader> reader;
    hr = fnReader(src.Get(), nullptr, &reader);
    if (FAILED(hr) || !reader) {
        std::fprintf(stderr, "ERROR: MFCreateSourceReaderFromMediaSource failed hr=0x%08X\n", static_cast<unsigned>(hr));
        if (hRw) FreeLibrary(hRw);
        src->Shutdown();
        MFShutdown();
        if (comInit) CoUninitialize();
        return 7;
    }

    ComPtr<IMFMediaType> curType;
    UINT32 w = 0, h = 0;
    if (SUCCEEDED(reader->GetCurrentMediaType(static_cast<DWORD>(MF_SOURCE_READER_FIRST_VIDEO_STREAM), &curType)) && curType) {
        MFGetAttributeSize(curType.Get(), MF_MT_FRAME_SIZE, &w, &h);
    }

    int gotFrames = 0;
    LONGLONG prevTs = -1;
    bool monotonic = true;
    int firstY = -1, firstUV = -1;
    for (int i = 0; i < wantFrames * 3 && gotFrames < wantFrames; ++i) {
        DWORD streamIdx = 0, flags = 0;
        LONGLONG ts = 0;
        ComPtr<IMFSample> sample;
        hr = reader->ReadSample(static_cast<DWORD>(MF_SOURCE_READER_FIRST_VIDEO_STREAM), 0, &streamIdx, &flags, &ts, &sample);
        if (FAILED(hr)) {
            std::fprintf(stderr, "ERROR: ReadSample failed hr=0x%08X\n", static_cast<unsigned>(hr));
            break;
        }
        if (sample) {
            if (prevTs >= 0 && ts <= prevTs) monotonic = false;
            prevTs = ts;
            ComPtr<IMFMediaBuffer> buf;
            if (SUCCEEDED(sample->ConvertToContiguousBuffer(&buf)) && buf) {
                BYTE* p = nullptr;
                DWORD curLen = 0;
                if (SUCCEEDED(buf->Lock(&p, nullptr, &curLen)) && p && curLen >= w * h + 2) {
                    firstY = p[0];
                    firstUV = p[w * h];
                    buf->Unlock();
                }
            }
            gotFrames++;
        }
    }

    std::wprintf(L"LIVE_MF_DEVICE=%ls\n", foundName.c_str());
    std::printf("LIVE_MF_RES=%ux%u FRAMES=%d MONOTONIC=%d LAST_Y=%d LAST_UV=%d\n", w, h, gotFrames, monotonic ? 1 : 0, firstY, firstUV);

    reader.Reset();
    src->Shutdown();
    target->ShutdownObject();
    if (hRw) FreeLibrary(hRw);
    MFShutdown();
    if (comInit) CoUninitialize();
    return (gotFrames >= wantFrames && monotonic) ? 0 : 8;
}

} // namespace

int wmain(int argc, wchar_t** argv) {
    if (argc < 2) {
        std::fprintf(stderr, "Usage: vcam_mf_ctl <supported|register|unregister|status|probe_live [name] [frames]>\n");
        return 1;
    }
    const std::wstring cmd = argv[1];
    if (cmd == L"supported") return CmdSupported();
    if (cmd == L"register") return CmdRegister(true, false);
    if (cmd == L"unregister") return CmdRegister(false, false);
    if (cmd == L"test_session") return CmdRegister(true, true);
    if (cmd == L"status") return CmdStatus();
    if (cmd == L"probe_live") {
        const wchar_t* name = (argc >= 3) ? argv[2] : vcam_mf::kFriendlyName;
        int frames = (argc >= 4) ? _wtoi(argv[3]) : 5;
        if (frames < 1) frames = 5;
        return CmdProbeLive(name, frames);
    }
    std::fwprintf(stderr, L"Unknown command: %ls\n", cmd.c_str());
    return 1;
}
