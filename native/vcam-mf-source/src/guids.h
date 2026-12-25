#pragma once

#include <windows.h>
#include <atomic>
#include <string>

namespace vcam_mf {

// Unique COM CLSID for FrameVCam Windows 11 Media Foundation virtual camera source.
// Strictly distinct from the DirectShow filter CLSID {7C4E9B21-6F3A-4D88-B9E2-5A1D3F8E4C01}.
// {8D5FA032-7A4B-4E99-CAF3-6B2E409F5D02}
inline constexpr GUID CLSID_FrameVCamMfSource = {
    0x8d5fa032, 0x7a4b, 0x4e99, { 0xca, 0xf3, 0x6b, 0x2e, 0x40, 0x9f, 0x5d, 0x02 }
};

inline constexpr wchar_t kClsidString[] = L"{8D5FA032-7A4B-4E99-CAF3-6B2E409F5D02}";
inline constexpr wchar_t kFriendlyName[] = L"FrameVCam (MF)";
inline constexpr wchar_t kProgramDataShmRelPath[] = L"\\FrameVCam\\shm\\vcam_mf.shm";

// PINNAME_VIDEO_CAPTURE {FB6C4281-0353-11D1-905F-0000C0CC16BA}
inline constexpr GUID kPinNameVideoCapture = {
    0xfb6c4281, 0x0353, 0x11d1, { 0x90, 0x5f, 0x00, 0x00, 0xc0, 0xcc, 0x16, 0xba }
};

// Global COM object / server lock counter for DllCanUnloadNow
extern std::atomic<long> g_dllRefCount;

inline void DllAddRef() noexcept { g_dllRefCount.fetch_add(1, std::memory_order_relaxed); }
inline void DllRelease() noexcept { g_dllRefCount.fetch_sub(1, std::memory_order_acq_rel); }

std::wstring GetDefaultShmFilePath();
std::wstring GetActiveShmFilePath();
void SetTestShmFilePath(const wchar_t* path);

} // namespace vcam_mf
