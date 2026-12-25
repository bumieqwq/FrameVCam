#pragma once

// Exact C++ ABI mirror of crates/vcam-proto/src/shm.rs (VCSH v1, 3-slot lock-free seqlock).
// Uses 100% PURE-RAM pagefile-backed CreateFileMappingW(INVALID_HANDLE_VALUE, ..., L"Global\\VCamMfShmV1")
// with ZERO disk I/O and ZERO SSD wear.

#include <windows.h>
#include <sddl.h>
#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstring>
#include <string>
#include <vector>

#include "guids.h"

namespace vcam_mf {

inline constexpr uint8_t kShmMagic[4] = { 'V', 'C', 'S', 'H' };
inline constexpr uint32_t kShmVersion = 1;
inline constexpr uint32_t kShmSlotCount = 3;
inline constexpr uint32_t kShmSlotCapacity = 13000000;
inline constexpr uint32_t kShmPixelFormatNv12 = 1;

struct alignas(64) ShmHeader {
    uint8_t magic[4];
    uint32_t version;
    std::atomic<uint32_t> state;       // 0 = inactive, 1 = active
    std::atomic<uint32_t> active_slot;
    std::atomic<uint64_t> write_seq;
    uint32_t slot_capacity;
    uint32_t slot_count;
    std::atomic<uint32_t> writer_pid;
    uint32_t reserved[7];
};

struct alignas(64) ShmSlotHeader {
    std::atomic<uint64_t> slot_seq;    // odd = writing, even = stable
    uint64_t frame_seq;
    uint32_t width;
    uint32_t height;
    uint32_t fps_num;
    uint32_t fps_den;
    uint32_t format;
    uint32_t rotation_deg;
    uint32_t mirror_h;
    uint32_t payload_len;
    uint64_t timestamp_ns;
    uint64_t pad;
};

static_assert(sizeof(ShmHeader) == 64, "ShmHeader size must match Rust 64B ABI");
static_assert(sizeof(ShmSlotHeader) == 64, "ShmSlotHeader size must match Rust 64B ABI");

inline constexpr size_t kShmHeaderSize = 64;
inline constexpr size_t kShmSlotHeaderSize = 64;
inline constexpr size_t kShmSlotStride = kShmSlotHeaderSize + kShmSlotCapacity;
inline constexpr size_t kShmTotalBytes = kShmHeaderSize + static_cast<size_t>(kShmSlotCount) * kShmSlotStride;

struct ShmFrameInfo {
    uint64_t seq = 0;
    uint32_t width = 0;
    uint32_t height = 0;
    uint32_t fps_num = 30;
    uint32_t fps_den = 1;
    uint32_t format = kShmPixelFormatNv12;
    uint32_t payload_len = 0;
};

enum class ShmReadResult {
    Frame,
    Unchanged,
    Inactive,
};

inline bool IsProcessAlive(uint32_t pid) noexcept {
    if (pid == 0) {
        return false;
    }
    HANDLE h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (!h) {
        // ERROR_ACCESS_DENIED means the process exists in another security context (Session 1 user vs LOCAL SERVICE).
        return GetLastError() == ERROR_ACCESS_DENIED;
    }
    DWORD code = 0;
    BOOL ok = GetExitCodeProcess(h, &code);
    CloseHandle(h);
    return ok && code == STILL_ACTIVE;
}

class ShmRamReader {
public:
    ShmRamReader() = default;
    ~ShmRamReader() { Close(); }

    ShmRamReader(const ShmRamReader&) = delete;
    ShmRamReader& operator=(const ShmRamReader&) = delete;

    void SetName(std::wstring name) {
        if (name != m_name) {
            Close();
            m_name = std::move(name);
        }
    }

    void Close() noexcept {
        if (m_view) {
            UnmapViewOfFile(m_view);
            m_view = nullptr;
        }
        if (m_map) {
            CloseHandle(m_map);
            m_map = nullptr;
        }
        m_stageBuf.clear();
    }

    // R1 Core: Open existing pure-RAM Global\VCamMfShmV1, or create it directly in pure RAM
    // using FrameServer's LOCAL SERVICE SeCreateGlobalPrivilege with explicit IU:RW SDDL.
    bool EnsureMapped() noexcept {
        if (m_view) {
            return true;
        }
        if (m_name.empty()) {
            return false;
        }

        // 1) Try opening an already-created pure-RAM mapping (e.g., created by R2 helper or elevated Desktop)
        HANDLE hMap = OpenFileMappingW(FILE_MAP_READ, FALSE, m_name.c_str());

        // 2) Otherwise create it in 100% pure RAM (INVALID_HANDLE_VALUE -> 0 bytes SSD write!)
        if (!hMap) {
            PSECURITY_DESCRIPTOR pSd = nullptr;
            SECURITY_ATTRIBUTES sa{};
            sa.nLength = sizeof(SECURITY_ATTRIBUTES);
            sa.bInheritHandle = FALSE;
            const BOOL sdOk = ConvertStringSecurityDescriptorToSecurityDescriptorW(
                kGlobalShmSddl, SDDL_REVISION_1, &pSd, nullptr
            );
            if (sdOk && pSd) {
                sa.lpSecurityDescriptor = pSd;
            }
            const DWORD maxHigh = static_cast<DWORD>(static_cast<uint64_t>(kShmTotalBytes) >> 32);
            const DWORD maxLow = static_cast<DWORD>(static_cast<uint64_t>(kShmTotalBytes) & 0xFFFFFFFFull);
            hMap = CreateFileMappingW(
                INVALID_HANDLE_VALUE,
                (sdOk && pSd) ? &sa : nullptr,
                PAGE_READWRITE,
                maxHigh,
                maxLow,
                m_name.c_str()
            );
            if (pSd) {
                LocalFree(pSd);
            }
        }
        if (!hMap) {
            return false;
        }

        const void* view = MapViewOfFile(hMap, FILE_MAP_READ, 0, 0, kShmTotalBytes);
        if (!view) {
            CloseHandle(hMap);
            return false;
        }
        m_map = hMap;
        m_view = reinterpret_cast<const uint8_t*>(view);
        return true;
    }

    bool PeekActiveGeometry(uint32_t& outW, uint32_t& outH, uint32_t& outFps) noexcept {
        if (!EnsureMapped()) {
            return false;
        }
        const auto* hdr = reinterpret_cast<const ShmHeader*>(m_view);
        if (std::memcmp(hdr->magic, kShmMagic, 4) != 0 || hdr->version != kShmVersion) {
            return false;
        }
        if (hdr->state.load(std::memory_order_acquire) == 0) {
            return false;
        }
        const uint32_t pid = hdr->writer_pid.load(std::memory_order_acquire);
        if (pid != 0 && !IsProcessAlive(pid)) {
            return false;
        }
        const uint32_t slotIdx = hdr->active_slot.load(std::memory_order_acquire) % kShmSlotCount;
        const auto* slot = reinterpret_cast<const ShmSlotHeader*>(m_view + kShmHeaderSize + slotIdx * kShmSlotStride);
        const uint64_t s1 = slot->slot_seq.load(std::memory_order_acquire);
        if (s1 == 0 || (s1 & 1) == 1) {
            return false;
        }
        const uint32_t w = slot->width;
        const uint32_t h = slot->height;
        const uint32_t fpsNum = slot->fps_num;
        const uint32_t fpsDen = slot->fps_den ? slot->fps_den : 1;
        std::atomic_thread_fence(std::memory_order_acquire);
        if (slot->slot_seq.load(std::memory_order_acquire) != s1) {
            return false;
        }
        if (w < 64 || h < 64 || w > 3840 || h > 3840) {
            return false;
        }
        outW = w & ~1u;
        outH = h & ~1u;
        outFps = std::clamp(fpsNum / fpsDen, 15u, 60u);
        return true;
    }

    ShmReadResult TryReadLatest(uint64_t lastSeq, std::vector<uint8_t>& outBuf, ShmFrameInfo& outInfo) noexcept {
        if (!EnsureMapped()) {
            return ShmReadResult::Inactive;
        }
        const auto* hdr = reinterpret_cast<const ShmHeader*>(m_view);
        if (std::memcmp(hdr->magic, kShmMagic, 4) != 0 || hdr->version != kShmVersion) {
            return ShmReadResult::Inactive;
        }
        if (hdr->state.load(std::memory_order_acquire) == 0) {
            return ShmReadResult::Inactive;
        }
        const uint32_t pid = hdr->writer_pid.load(std::memory_order_acquire);
        if (pid != 0 && !IsProcessAlive(pid)) {
            return ShmReadResult::Inactive;
        }
        const uint64_t seq = hdr->write_seq.load(std::memory_order_acquire);
        if (seq == 0) {
            return ShmReadResult::Inactive;
        }
        if (seq == lastSeq) {
            return ShmReadResult::Unchanged;
        }

        for (int attempt = 0; attempt < 4; ++attempt) {
            const uint32_t slotIdx = hdr->active_slot.load(std::memory_order_acquire) % kShmSlotCount;
            const uint8_t* slotBase = m_view + kShmHeaderSize + static_cast<size_t>(slotIdx) * kShmSlotStride;
            const auto* slot = reinterpret_cast<const ShmSlotHeader*>(slotBase);
            const uint8_t* slotData = slotBase + kShmSlotHeaderSize;

            const uint64_t s1 = slot->slot_seq.load(std::memory_order_acquire);
            if (s1 == 0 || (s1 & 1) == 1) {
                YieldProcessor();
                continue;
            }

            ShmFrameInfo info{};
            info.seq = slot->frame_seq;
            info.width = slot->width;
            info.height = slot->height;
            info.fps_num = slot->fps_num ? slot->fps_num : 30;
            info.fps_den = slot->fps_den ? slot->fps_den : 1;
            info.format = slot->format;
            info.payload_len = slot->payload_len;

            if (info.width < 16 || info.height < 16 || info.width > 3840 || info.height > 3840) {
                continue;
            }
            const uint64_t minBytes = (info.format == kShmPixelFormatNv12)
                ? (static_cast<uint64_t>(info.width) * static_cast<uint64_t>(info.height) * 3ull / 2ull)
                : 1ull;
            if (info.payload_len == 0 || info.payload_len < minBytes || info.payload_len > kShmSlotCapacity) {
                continue;
            }
            try {
                m_stageBuf.resize(info.payload_len);
            } catch (const std::bad_alloc&) {
                return ShmReadResult::Unchanged;
            }
            std::memcpy(m_stageBuf.data(), slotData, info.payload_len);
            std::atomic_thread_fence(std::memory_order_acquire);
            const uint64_t s2 = slot->slot_seq.load(std::memory_order_acquire);
            if (s1 == s2) {
                if (info.seq == lastSeq) {
                    return ShmReadResult::Unchanged;
                }
                // Atomic O(1) commit: caller's outBuf is NEVER mutated on a torn seqlock retry.
                outBuf.swap(m_stageBuf);
                outInfo = info;
                return ShmReadResult::Frame;
            }
        }
        return ShmReadResult::Unchanged;
    }

private:
    std::wstring m_name;
    HANDLE m_map = nullptr;
    const uint8_t* m_view = nullptr;
    std::vector<uint8_t> m_stageBuf;
};

inline void FillBlackLetterboxNv12(uint8_t* dst, uint32_t dstW, uint32_t dstH, uint32_t dstPitch) noexcept {
    for (uint32_t y = 0; y < dstH; ++y) {
        std::memset(dst + static_cast<size_t>(y) * dstPitch, 16, dstW);
    }
    uint8_t* uvBase = dst + static_cast<size_t>(dstH) * dstPitch;
    for (uint32_t y = 0; y < dstH / 2; ++y) {
        std::memset(uvBase + static_cast<size_t>(y) * dstPitch, 128, dstW);
    }
}

inline void CopyOrScaleNv12(
    const uint8_t* src,
    uint32_t srcW,
    uint32_t srcH,
    uint8_t* dst,
    uint32_t dstW,
    uint32_t dstH,
    uint32_t dstPitch
) noexcept {
    if (!src || !dst || srcW < 2 || srcH < 2 || dstW < 2 || dstH < 2) {
        return;
    }
    const uint8_t* srcY = src;
    const uint8_t* srcUV = src + static_cast<size_t>(srcW) * srcH;
    uint8_t* dstY = dst;
    uint8_t* dstUV = dst + static_cast<size_t>(dstH) * dstPitch;

    if (srcW == dstW && srcH == dstH) {
        for (uint32_t y = 0; y < dstH; ++y) {
            std::memcpy(dstY + static_cast<size_t>(y) * dstPitch, srcY + static_cast<size_t>(y) * srcW, dstW);
        }
        for (uint32_t y = 0; y < dstH / 2; ++y) {
            std::memcpy(dstUV + static_cast<size_t>(y) * dstPitch, srcUV + static_cast<size_t>(y) * srcW, dstW);
        }
        return;
    }

    FillBlackLetterboxNv12(dst, dstW, dstH, dstPitch);
    const double scale = std::min(static_cast<double>(dstW) / srcW, static_cast<double>(dstH) / srcH);
    uint32_t fitW = std::max(2u, static_cast<uint32_t>(srcW * scale) & ~1u);
    uint32_t fitH = std::max(2u, static_cast<uint32_t>(srcH * scale) & ~1u);
    if (fitW > dstW) fitW = dstW & ~1u;
    if (fitH > dstH) fitH = dstH & ~1u;
    const uint32_t offX = ((dstW - fitW) / 2) & ~1u;
    const uint32_t offY = ((dstH - fitH) / 2) & ~1u;

    for (uint32_t y = 0; y < fitH; ++y) {
        const uint32_t sy = (static_cast<uint64_t>(y) * srcH) / fitH;
        const uint8_t* sRow = srcY + static_cast<size_t>(sy) * srcW;
        uint8_t* dRow = dstY + static_cast<size_t>(offY + y) * dstPitch + offX;
        for (uint32_t x = 0; x < fitW; ++x) {
            const uint32_t sx = (static_cast<uint64_t>(x) * srcW) / fitW;
            dRow[x] = sRow[sx];
        }
    }
    for (uint32_t y = 0; y < fitH / 2; ++y) {
        const uint32_t sy = (static_cast<uint64_t>(y) * (srcH / 2)) / (fitH / 2);
        const uint8_t* sRow = srcUV + static_cast<size_t>(sy) * srcW;
        uint8_t* dRow = dstUV + static_cast<size_t>(offY / 2 + y) * dstPitch + offX;
        for (uint32_t x = 0; x < fitW / 2; ++x) {
            const uint32_t sx = ((static_cast<uint64_t>(x) * (srcW / 2)) / (fitW / 2)) * 2;
            dRow[x * 2] = sRow[sx];
            dRow[x * 2 + 1] = sRow[sx + 1];
        }
    }
}

inline uint8_t ClampU8(int v) noexcept {
    return static_cast<uint8_t>(v < 0 ? 0 : (v > 255 ? 255 : v));
}

inline void ConvertNv12ToRgb32(
    const uint8_t* nv12,
    uint32_t w,
    uint32_t h,
    uint8_t* dst,
    int32_t dstPitch
) noexcept {
    const uint8_t* yPlane = nv12;
    const uint8_t* uvPlane = nv12 + static_cast<size_t>(w) * h;
    for (uint32_t y = 0; y < h; ++y) {
        const uint8_t* yRow = yPlane + static_cast<size_t>(y) * w;
        const uint8_t* uvRow = uvPlane + static_cast<size_t>(y / 2) * w;
        uint8_t* dRow = dst + static_cast<ptrdiff_t>(y) * dstPitch;
        for (uint32_t x = 0; x < w; ++x) {
            const int c = static_cast<int>(yRow[x]) - 16;
            const int d = static_cast<int>(uvRow[(x & ~1u)]) - 128;
            const int e = static_cast<int>(uvRow[(x & ~1u) + 1]) - 128;
            const int r = (298 * c + 409 * e + 128) >> 8;
            const int g = (298 * c - 100 * d - 208 * e + 128) >> 8;
            const int b = (298 * c + 516 * d + 128) >> 8;
            dRow[x * 4 + 0] = ClampU8(b);
            dRow[x * 4 + 1] = ClampU8(g);
            dRow[x * 4 + 2] = ClampU8(r);
            dRow[x * 4 + 3] = 255;
        }
    }
}

} // namespace vcam_mf
