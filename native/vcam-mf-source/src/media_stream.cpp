#include "media_stream.h"
#include "guids.h"
#include "media_source.h"
#include "standby_card.h"

#include <algorithm>
#include <cstring>

using Microsoft::WRL::ComPtr;

namespace vcam_mf {

namespace {

struct ResPreset {
    uint32_t w;
    uint32_t h;
    uint32_t fps;
};

constexpr ResPreset kStandardPresets[] = {
    { 1920, 1080, 60 },
    { 1920, 1080, 30 },
    { 1280,  720, 60 },
    { 1280,  720, 30 },
    { 2560, 1440, 60 },
    { 3840, 2160, 60 },
    { 1080, 1920, 60 },
    {  720, 1280, 60 },
    {  848,  480, 30 },
    {  640,  480, 30 },
};

} // namespace

FrameVCamMediaStream::FrameVCamMediaStream() {
    DllAddRef();
}

FrameVCamMediaStream::~FrameVCamMediaStream() {
    ReleaseD3DResourcesLocked();
    DllRelease();
}

HRESULT FrameVCamMediaStream::CreateVideoMediaType(
    const GUID& subtype,
    uint32_t width,
    uint32_t height,
    uint32_t fps,
    IMFMediaType** ppType
) {
    if (!ppType) {
        return E_POINTER;
    }
    *ppType = nullptr;
    ComPtr<IMFMediaType> mt;
    HRESULT hr = MFCreateMediaType(&mt);
    if (FAILED(hr)) return hr;

    const bool isNv12 = (subtype == MFVideoFormat_NV12);
    const LONG stride = isNv12 ? static_cast<LONG>(width) : static_cast<LONG>(width * 4);
    const UINT32 sampleSize = isNv12 ? (width * height * 3 / 2) : (width * height * 4);
    const UINT32 avgBitrate = static_cast<UINT32>(std::min<uint64_t>(
        static_cast<uint64_t>(sampleSize) * 8ull * fps,
        0x7FFF0000ull
    ));

    hr = mt->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video);
    if (SUCCEEDED(hr)) hr = mt->SetGUID(MF_MT_SUBTYPE, subtype);
    if (SUCCEEDED(hr)) hr = mt->SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive);
    if (SUCCEEDED(hr)) hr = mt->SetUINT32(MF_MT_ALL_SAMPLES_INDEPENDENT, TRUE);
    if (SUCCEEDED(hr)) hr = mt->SetUINT32(MF_MT_FIXED_SIZE_SAMPLES, TRUE);
    if (SUCCEEDED(hr)) hr = mt->SetUINT32(MF_MT_SAMPLE_SIZE, sampleSize);
    if (SUCCEEDED(hr)) hr = mt->SetUINT32(MF_MT_DEFAULT_STRIDE, static_cast<UINT32>(stride));
    if (SUCCEEDED(hr)) hr = mt->SetUINT32(MF_MT_AVG_BITRATE, avgBitrate);
    if (SUCCEEDED(hr)) hr = MFSetAttributeSize(mt.Get(), MF_MT_FRAME_SIZE, width, height);
    if (SUCCEEDED(hr)) hr = MFSetAttributeRatio(mt.Get(), MF_MT_FRAME_RATE, fps, 1);
    if (SUCCEEDED(hr)) hr = MFSetAttributeRatio(mt.Get(), MF_MT_FRAME_RATE_RANGE_MIN, 15, 1);
    if (SUCCEEDED(hr)) hr = MFSetAttributeRatio(mt.Get(), MF_MT_FRAME_RATE_RANGE_MAX, 60, 1);
    if (SUCCEEDED(hr)) hr = MFSetAttributeRatio(mt.Get(), MF_MT_PIXEL_ASPECT_RATIO, 1, 1);
    if (SUCCEEDED(hr)) hr = mt->SetUINT32(MF_MT_VIDEO_PRIMARIES, MFVideoPrimaries_BT709);
    if (SUCCEEDED(hr)) hr = mt->SetUINT32(MF_MT_YUV_MATRIX, MFVideoTransferMatrix_BT601);
    if (SUCCEEDED(hr)) hr = mt->SetUINT32(MF_MT_VIDEO_NOMINAL_RANGE, MFNominalRange_16_235);
    if (FAILED(hr)) return hr;

    *ppType = mt.Detach();
    return S_OK;
}

HRESULT FrameVCamMediaStream::Initialize(std::shared_ptr<SourceLifetimeGate> parentGate, DWORD streamId) {
    if (!parentGate) {
        return E_POINTER;
    }
    std::lock_guard<std::mutex> guard(m_lock);
    m_parentGate = std::move(parentGate);
    m_streamId = streamId;
    m_shm.SetName(GetActiveShmName());
    // Eagerly create/open pure-RAM Global\VCamMfShmV1 inside LOCAL SERVICE FrameServer (R1 zero-UAC!)
    m_shm.EnsureMapped();

    HRESULT hr = MFCreateEventQueue(&m_eventQueue);
    if (FAILED(hr)) return hr;

    hr = MFCreateAttributes(&m_streamAttrs, 8);
    if (FAILED(hr)) return hr;
    m_streamAttrs->SetUINT32(MF_DEVICESTREAM_STREAM_ID, streamId);
    m_streamAttrs->SetGUID(MF_DEVICESTREAM_STREAM_CATEGORY, kPinNameVideoCapture);
    m_streamAttrs->SetUINT32(MF_DEVICESTREAM_FRAMESERVER_SHARED, 1);
    m_streamAttrs->SetUINT32(MF_DEVICESTREAM_ATTRIBUTE_FRAMESOURCE_TYPES, MFFrameSourceTypes_Color);

    // Build ordered preset list; prioritize active SHM geometry if writer is already running.
    std::vector<ResPreset> ordered;
    uint32_t activeW = 0, activeH = 0, activeFps = 0;
    if (m_shm.PeekActiveGeometry(activeW, activeH, activeFps)) {
        ordered.push_back({ activeW, activeH, activeFps });
    }
    for (const auto& p : kStandardPresets) {
        bool dup = false;
        for (const auto& e : ordered) {
            if (e.w == p.w && e.h == p.h && e.fps == p.fps) {
                dup = true;
                break;
            }
        }
        if (!dup) {
            ordered.push_back(p);
        }
    }

    std::vector<ComPtr<IMFMediaType>> types;
    types.reserve(ordered.size() * 2);
    for (const auto& p : ordered) {
        ComPtr<IMFMediaType> nv12;
        if (SUCCEEDED(CreateVideoMediaType(MFVideoFormat_NV12, p.w, p.h, p.fps, &nv12))) {
            types.push_back(nv12);
        }
    }
    for (const auto& p : ordered) {
        ComPtr<IMFMediaType> rgb32;
        if (SUCCEEDED(CreateVideoMediaType(MFVideoFormat_RGB32, p.w, p.h, p.fps, &rgb32))) {
            types.push_back(rgb32);
        }
    }
    if (types.empty()) {
        return E_FAIL;
    }

    std::vector<IMFMediaType*> rawTypes;
    rawTypes.reserve(types.size());
    for (auto& t : types) {
        rawTypes.push_back(t.Get());
    }

    hr = MFCreateStreamDescriptor(
        streamId,
        static_cast<DWORD>(rawTypes.size()),
        rawTypes.data(),
        &m_streamDesc
    );
    if (FAILED(hr)) return hr;

    // Mirror essential FrameServer attributes directly onto IMFStreamDescriptor as well
    m_streamDesc->SetUINT32(MF_DEVICESTREAM_STREAM_ID, streamId);
    m_streamDesc->SetGUID(MF_DEVICESTREAM_STREAM_CATEGORY, kPinNameVideoCapture);
    m_streamDesc->SetUINT32(MF_DEVICESTREAM_FRAMESERVER_SHARED, 1);
    m_streamDesc->SetUINT32(MF_DEVICESTREAM_ATTRIBUTE_FRAMESOURCE_TYPES, MFFrameSourceTypes_Color);

    ComPtr<IMFMediaTypeHandler> handler;
    hr = m_streamDesc->GetMediaTypeHandler(&handler);
    if (SUCCEEDED(hr) && handler) {
        hr = handler->SetCurrentMediaType(rawTypes[0]);
    }
    if (FAILED(hr)) return hr;

    m_subtype = MFVideoFormat_NV12;
    m_width = ordered[0].w;
    m_height = ordered[0].h;
    m_fps = ordered[0].fps;
    return S_OK;
}

HRESULT FrameVCamMediaStream::GetStreamDescriptorPtr(IMFStreamDescriptor** ppSD) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;
    if (!ppSD) return E_POINTER;
    *ppSD = m_streamDesc.Get();
    if (*ppSD) (*ppSD)->AddRef();
    return (*ppSD) ? S_OK : E_UNEXPECTED;
}

HRESULT FrameVCamMediaStream::GetStreamAttributesPtr(IMFAttributes** ppAttrs) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;
    if (!ppAttrs) return E_POINTER;
    *ppAttrs = m_streamAttrs.Get();
    if (*ppAttrs) (*ppAttrs)->AddRef();
    return (*ppAttrs) ? S_OK : E_UNEXPECTED;
}

HRESULT FrameVCamMediaStream::ApplyMediaType(IMFMediaType* pMediaType) {
    if (!pMediaType) return S_OK;
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;

    GUID sub = GUID_NULL;
    UINT32 w = 0, h = 0, fpsNum = 30, fpsDen = 1;
    if (SUCCEEDED(pMediaType->GetGUID(MF_MT_SUBTYPE, &sub))) {
        if (sub == MFVideoFormat_NV12 || sub == MFVideoFormat_RGB32) {
            m_subtype = sub;
        }
    }
    if (SUCCEEDED(MFGetAttributeSize(pMediaType, MF_MT_FRAME_SIZE, &w, &h)) && w >= 64 && h >= 64) {
        m_width = w & ~1u;
        m_height = h & ~1u;
    }
    if (SUCCEEDED(MFGetAttributeRatio(pMediaType, MF_MT_FRAME_RATE, &fpsNum, &fpsDen)) && fpsDen > 0 && fpsNum > 0) {
        m_fps = std::clamp(fpsNum / fpsDen, 15u, 60u);
    }

    if (m_streamDesc) {
        ComPtr<IMFMediaTypeHandler> handler;
        if (SUCCEEDED(m_streamDesc->GetMediaTypeHandler(&handler)) && handler) {
            handler->SetCurrentMediaType(pMediaType);
        }
    }
    return S_OK;
}

HRESULT FrameVCamMediaStream::SetD3DManager(IUnknown* pManager) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;
    ReleaseD3DResourcesLocked();
    if (!pManager) {
        return S_OK;
    }
    ComPtr<IMFDXGIDeviceManager> mgr;
    HRESULT hr = pManager->QueryInterface(IID_PPV_ARGS(&mgr));
    if (FAILED(hr)) {
        return hr;
    }
    m_dxgiManager = mgr;
    m_dxgiManager->OpenDeviceHandle(&m_dxgiDeviceHandle);
    return S_OK;
}

HRESULT FrameVCamMediaStream::SetAllocator(IMFVideoSampleAllocatorEx* pAllocator) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;
    m_allocator = pAllocator;
    return S_OK;
}

void FrameVCamMediaStream::ReleaseD3DResourcesLocked() {
    m_stagingTex.Reset();
    m_stagingDevice.Reset();
    m_stagingW = 0;
    m_stagingH = 0;
    m_stagingFmt = DXGI_FORMAT_UNKNOWN;
    if (m_dxgiManager && m_dxgiDeviceHandle) {
        m_dxgiManager->CloseDeviceHandle(m_dxgiDeviceHandle);
        m_dxgiDeviceHandle = nullptr;
    }
    m_dxgiManager.Reset();
}

HRESULT FrameVCamMediaStream::Start(const PROPVARIANT* pvarStartPosition) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire) || !m_eventQueue) return MF_E_SHUTDOWN;
    m_shm.SetName(GetActiveShmName());
    m_shm.EnsureMapped();
    m_state.store(MF_STREAM_STATE_RUNNING, std::memory_order_release);
    m_lastSampleTime = 0;

    PROPVARIANT var{};
    PropVariantInit(&var);
    if (pvarStartPosition && pvarStartPosition->vt != VT_EMPTY) {
        PropVariantCopy(&var, pvarStartPosition);
    } else {
        var.vt = VT_I8;
        var.hVal.QuadPart = MFGetSystemTime();
    }
    HRESULT hr = m_eventQueue->QueueEventParamVar(MEStreamStarted, GUID_NULL, S_OK, &var);
    PropVariantClear(&var);
    return hr;
}

HRESULT FrameVCamMediaStream::Stop() {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire) || !m_eventQueue) return MF_E_SHUTDOWN;
    m_state.store(MF_STREAM_STATE_STOPPED, std::memory_order_release);
    return m_eventQueue->QueueEventParamVar(MEStreamStopped, GUID_NULL, S_OK, nullptr);
}

HRESULT FrameVCamMediaStream::Shutdown() {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.exchange(true, std::memory_order_acq_rel)) {
        return S_OK;
    }
    m_state.store(MF_STREAM_STATE_STOPPED, std::memory_order_release);
    m_allocator.Reset();
    ReleaseD3DResourcesLocked();
    m_shm.Close();
    if (m_eventQueue) {
        m_eventQueue->Shutdown();
        m_eventQueue.Reset();
    }
    m_streamDesc.Reset();
    m_streamAttrs.Reset();
    m_parentGate.reset();
    m_hasActiveFrame = false;
    m_cachedSrcW = 0;
    m_cachedSrcH = 0;
    m_standbyBaseNv12.clear();
    m_shmScratch.clear();
    m_nv12Work.clear();
    m_dxgiResizeScratch.clear();
    return S_OK;
}

// IMFMediaEventGenerator
STDMETHODIMP FrameVCamMediaStream::GetEvent(DWORD dwFlags, IMFMediaEvent** ppEvent) {
    ComPtr<IMFMediaEventQueue> q;
    {
        std::lock_guard<std::mutex> guard(m_lock);
        if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;
        q = m_eventQueue;
    }
    return q ? q->GetEvent(dwFlags, ppEvent) : MF_E_SHUTDOWN;
}

STDMETHODIMP FrameVCamMediaStream::BeginGetEvent(IMFAsyncCallback* pCallback, IUnknown* punkState) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire) || !m_eventQueue) return MF_E_SHUTDOWN;
    return m_eventQueue->BeginGetEvent(pCallback, punkState);
}

STDMETHODIMP FrameVCamMediaStream::EndGetEvent(IMFAsyncResult* pResult, IMFMediaEvent** ppEvent) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire) || !m_eventQueue) return MF_E_SHUTDOWN;
    return m_eventQueue->EndGetEvent(pResult, ppEvent);
}

STDMETHODIMP FrameVCamMediaStream::QueueEvent(
    MediaEventType met,
    REFGUID guidExtendedType,
    HRESULT hrStatus,
    const PROPVARIANT* pvValue
) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire) || !m_eventQueue) return MF_E_SHUTDOWN;
    return m_eventQueue->QueueEventParamVar(met, guidExtendedType, hrStatus, pvValue);
}

// IMFMediaStream
STDMETHODIMP FrameVCamMediaStream::GetMediaSource(IMFMediaSource** ppMediaSource) {
    if (!ppMediaSource) return E_POINTER;
    *ppMediaSource = nullptr;

    std::shared_ptr<SourceLifetimeGate> gate;
    {
        std::lock_guard<std::mutex> guard(m_lock);
        if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;
        gate = m_parentGate;
    }
    if (!gate) return MF_E_SHUTDOWN;

    // Acquire gate outside m_lock (strict lock order: never invert Source::Release -> ~Source -> Stream::Shutdown).
    std::lock_guard<std::mutex> gateGuard(gate->mutex);
    if (!gate->alive || !gate->source) return MF_E_SHUTDOWN;
    return gate->source->QueryInterface(IID_PPV_ARGS(ppMediaSource));
}

STDMETHODIMP FrameVCamMediaStream::GetStreamDescriptor(IMFStreamDescriptor** ppStreamDescriptor) {
    return GetStreamDescriptorPtr(ppStreamDescriptor);
}

HRESULT FrameVCamMediaStream::FillDxgiTextureBuffer(
    IMFMediaBuffer* pBuf,
    const uint8_t* nv12Tight,
    uint32_t w,
    uint32_t h,
    bool isNv12
) {
    ComPtr<IMFDXGIBuffer> dxgiBuf;
    HRESULT hr = pBuf->QueryInterface(IID_PPV_ARGS(&dxgiBuf));
    if (FAILED(hr)) return hr;

    ComPtr<ID3D11Texture2D> dstTex;
    hr = dxgiBuf->GetResource(IID_PPV_ARGS(&dstTex));
    if (FAILED(hr)) return hr;

    UINT subresource = 0;
    dxgiBuf->GetSubresourceIndex(&subresource);

    D3D11_TEXTURE2D_DESC dstDesc{};
    dstTex->GetDesc(&dstDesc);

    ComPtr<ID3D11Device> device;
    bool lockedViaMgr = false;
    if (m_dxgiManager && m_dxgiDeviceHandle) {
        if (SUCCEEDED(m_dxgiManager->LockDevice(m_dxgiDeviceHandle, IID_PPV_ARGS(&device), TRUE))) {
            lockedViaMgr = true;
        }
    }
    if (!device) {
        dstTex->GetDevice(&device);
    }
    if (!device) return E_FAIL;

    ComPtr<ID3D11DeviceContext> ctx;
    device->GetImmediateContext(&ctx);
    if (!ctx) {
        if (lockedViaMgr) m_dxgiManager->UnlockDevice(m_dxgiDeviceHandle, FALSE);
        return E_FAIL;
    }

    if (!m_stagingTex || m_stagingDevice.Get() != device.Get() ||
        m_stagingW != dstDesc.Width || m_stagingH != dstDesc.Height || m_stagingFmt != dstDesc.Format) {
        m_stagingTex.Reset();
        m_stagingDevice.Reset();
        D3D11_TEXTURE2D_DESC stDesc{};
        stDesc.Width = dstDesc.Width;
        stDesc.Height = dstDesc.Height;
        stDesc.MipLevels = 1;
        stDesc.ArraySize = 1;
        stDesc.Format = dstDesc.Format;
        stDesc.SampleDesc.Count = 1;
        stDesc.Usage = D3D11_USAGE_STAGING;
        stDesc.CPUAccessFlags = D3D11_CPU_ACCESS_WRITE;
        hr = device->CreateTexture2D(&stDesc, nullptr, &m_stagingTex);
        if (FAILED(hr)) {
            if (lockedViaMgr) m_dxgiManager->UnlockDevice(m_dxgiDeviceHandle, FALSE);
            return hr;
        }
        m_stagingDevice = device;
        m_stagingW = dstDesc.Width;
        m_stagingH = dstDesc.Height;
        m_stagingFmt = dstDesc.Format;
    }

    D3D11_MAPPED_SUBRESOURCE mapped{};
    hr = ctx->Map(m_stagingTex.Get(), 0, D3D11_MAP_WRITE, 0, &mapped);
    if (SUCCEEDED(hr)) {
        auto* dstPtr = static_cast<uint8_t*>(mapped.pData);
        if (dstDesc.Format == DXGI_FORMAT_NV12 || isNv12) {
            CopyOrScaleNv12(nv12Tight, w, h, dstPtr, dstDesc.Width, dstDesc.Height, mapped.RowPitch);
        } else {
            if (w == dstDesc.Width && h == dstDesc.Height) {
                ConvertNv12ToRgb32(nv12Tight, w, h, dstPtr, static_cast<int32_t>(mapped.RowPitch));
            } else {
                const size_t needResize = static_cast<size_t>(dstDesc.Width) * dstDesc.Height * 3 / 2;
                if (m_dxgiResizeScratch.size() != needResize) {
                    m_dxgiResizeScratch.resize(needResize);
                }
                CopyOrScaleNv12(nv12Tight, w, h, m_dxgiResizeScratch.data(), dstDesc.Width, dstDesc.Height, dstDesc.Width);
                ConvertNv12ToRgb32(m_dxgiResizeScratch.data(), dstDesc.Width, dstDesc.Height, dstPtr, static_cast<int32_t>(mapped.RowPitch));
            }
        }
        ctx->Unmap(m_stagingTex.Get(), 0);
        ctx->CopySubresourceRegion(dstTex.Get(), subresource, 0, 0, 0, m_stagingTex.Get(), 0, nullptr);
    }

    if (lockedViaMgr) {
        m_dxgiManager->UnlockDevice(m_dxgiDeviceHandle, FALSE);
    }
    return hr;
}

HRESULT FrameVCamMediaStream::FillCpuBuffer(
    IMFMediaBuffer* pBuf,
    const uint8_t* nv12Tight,
    uint32_t w,
    uint32_t h,
    bool isNv12
) {
    ComPtr<IMF2DBuffer> buf2d;
    if (SUCCEEDED(pBuf->QueryInterface(IID_PPV_ARGS(&buf2d))) && buf2d) {
        BYTE* scan0 = nullptr;
        LONG pitch = 0;
        HRESULT hr = buf2d->Lock2D(&scan0, &pitch);
        if (SUCCEEDED(hr)) {
            if (isNv12) {
                const uint32_t absPitch = static_cast<uint32_t>(pitch < 0 ? -pitch : pitch);
                CopyOrScaleNv12(nv12Tight, w, h, scan0, w, h, absPitch);
            } else {
                ConvertNv12ToRgb32(nv12Tight, w, h, scan0, static_cast<int32_t>(pitch));
            }
            buf2d->Unlock2D();
            pBuf->SetCurrentLength(isNv12 ? (w * h * 3 / 2) : (w * h * 4));
            return S_OK;
        }
    }

    BYTE* data = nullptr;
    DWORD maxLen = 0;
    HRESULT hr = pBuf->Lock(&data, &maxLen, nullptr);
    if (FAILED(hr)) return hr;
    const uint32_t req = isNv12 ? (w * h * 3 / 2) : (w * h * 4);
    if (maxLen >= req) {
        if (isNv12) {
            CopyOrScaleNv12(nv12Tight, w, h, data, w, h, w);
        } else {
            ConvertNv12ToRgb32(nv12Tight, w, h, data, static_cast<int32_t>(w * 4));
        }
        pBuf->SetCurrentLength(req);
    }
    pBuf->Unlock();
    return (maxLen >= req) ? S_OK : MF_E_BUFFERTOOSMALL;
}

HRESULT FrameVCamMediaStream::AllocateAndFillSample(IMFSample** ppSample) {
    if (!ppSample) return E_POINTER;
    *ppSample = nullptr;

    const uint32_t w = m_width;
    const uint32_t h = m_height;
    const uint32_t fps = m_fps ? m_fps : 30;
    const bool isNv12 = (m_subtype == MFVideoFormat_NV12);
    const size_t tightBytes = static_cast<size_t>(w) * h * 3 / 2;

    if (m_nv12Work.size() != tightBytes) {
        m_nv12Work.resize(tightBytes);
    }

    // Read latest frame from pure-RAM Global\VCamMfShmV1 (seqlock); revert immediately to SMPTE TV card if inactive.
    ShmFrameInfo info{};
    const ShmReadResult res = m_shm.TryReadLatest(m_lastShmSeq, m_shmScratch, info);
    if (res == ShmReadResult::Frame) {
        m_lastShmSeq = info.seq;
        if (info.format == kShmPixelFormatNv12 &&
            info.width >= 16 && info.height >= 16 &&
            info.payload_len >= info.width * info.height * 3 / 2) {
            CopyOrScaleNv12(m_shmScratch.data(), info.width, info.height, m_nv12Work.data(), w, h, w);
            m_cachedSrcW = info.width;
            m_cachedSrcH = info.height;
            m_hasActiveFrame = true;
        }
    } else if (res == ShmReadResult::Inactive) {
        m_hasActiveFrame = false;
        m_lastShmSeq = 0;
    } else if (res == ShmReadResult::Unchanged && m_hasActiveFrame &&
               m_cachedSrcW >= 16 && m_cachedSrcH >= 16 &&
               m_shmScratch.size() >= static_cast<size_t>(m_cachedSrcW) * m_cachedSrcH * 3 / 2) {
        // Re-scale cached active frame safely if stream output resolution changed dynamically
        CopyOrScaleNv12(m_shmScratch.data(), m_cachedSrcW, m_cachedSrcH, m_nv12Work.data(), w, h, w);
    }

    if (!m_hasActiveFrame) {
        if (m_standbyW != w || m_standbyH != h || m_standbyBaseNv12.size() != tightBytes) {
            BuildSmpteStandbyCardNv12(m_standbyBaseNv12, w, h, "FRAMEVCAM (MF)");
            m_standbyW = w;
            m_standbyH = h;
        }
        std::memcpy(m_nv12Work.data(), m_standbyBaseNv12.data(), tightBytes);
        OverlaySmpteHeartbeatPulseNv12(m_nv12Work.data(), w, h, m_standbyTick++);
    }

    ComPtr<IMFSample> sample;
    HRESULT hr = E_FAIL;
    if (m_allocator) {
        hr = m_allocator->AllocateSample(&sample);
    }
    if (FAILED(hr) || !sample) {
        hr = MFCreateSample(&sample);
        if (FAILED(hr)) return hr;
        ComPtr<IMFMediaBuffer> buf;
        const DWORD fourcc = isNv12 ? 0x3231564Eu /* 'NV12' */ : 22u /* D3DFMT_X8R8G8B8 */;
        hr = MFCreate2DMediaBuffer(w, h, fourcc, FALSE, &buf);
        if (FAILED(hr)) {
            hr = MFCreateMemoryBuffer(isNv12 ? (w * h * 3 / 2) : (w * h * 4), &buf);
            if (FAILED(hr)) return hr;
        }
        hr = sample->AddBuffer(buf.Get());
        if (FAILED(hr)) return hr;
    }

    ComPtr<IMFMediaBuffer> buf;
    hr = sample->GetBufferByIndex(0, &buf);
    if (FAILED(hr)) return hr;

    ComPtr<IMFDXGIBuffer> dxgiProbe;
    if (SUCCEEDED(buf.As(&dxgiProbe)) && dxgiProbe) {
        hr = FillDxgiTextureBuffer(buf.Get(), m_nv12Work.data(), w, h, isNv12);
    } else {
        hr = FillCpuBuffer(buf.Get(), m_nv12Work.data(), w, h, isNv12);
    }
    if (FAILED(hr)) return hr;

    const LONGLONG duration = 10000000LL / static_cast<LONGLONG>(fps);
    LONGLONG now = MFGetSystemTime();
    if (m_lastSampleTime > 0 && now <= m_lastSampleTime) {
        now = m_lastSampleTime + 10000LL;
    }
    m_lastSampleTime = now;

    sample->SetSampleTime(now);
    sample->SetSampleDuration(duration);
    sample->SetUINT32(MFSampleExtension_CleanPoint, 1);

    *ppSample = sample.Detach();
    return S_OK;
}

STDMETHODIMP FrameVCamMediaStream::RequestSample(IUnknown* pToken) {
    // Pace sample emission cleanly outside the lock when waiting between frames
    {
        uint32_t fps = 30;
        LONGLONG lastTs = 0;
        {
            std::lock_guard<std::mutex> guard(m_lock);
            if (m_shutdown.load(std::memory_order_acquire) || !m_eventQueue) return MF_E_SHUTDOWN;
            if (m_state.load(std::memory_order_acquire) == MF_STREAM_STATE_STOPPED) return MF_E_INVALIDREQUEST;
            fps = m_fps ? m_fps : 30;
            lastTs = m_lastSampleTime;
        }
        if (lastTs > 0) {
            const LONGLONG frameDur = 10000000LL / static_cast<LONGLONG>(fps);
            const LONGLONG target = lastTs + frameDur;
            while (!m_shutdown.load(std::memory_order_acquire) &&
                   m_state.load(std::memory_order_acquire) != MF_STREAM_STATE_STOPPED) {
                const LONGLONG now = MFGetSystemTime();
                if (now >= target) break;
                const DWORD sleepMs = static_cast<DWORD>(std::min<LONGLONG>((target - now) / 10000LL, 4LL));
                Sleep(sleepMs > 0 ? sleepMs : 1);
            }
        }
    }

    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire) || !m_eventQueue) return MF_E_SHUTDOWN;
    if (m_state.load(std::memory_order_acquire) == MF_STREAM_STATE_STOPPED) return MF_E_INVALIDREQUEST;

    ComPtr<IMFSample> sample;
    HRESULT hr = AllocateAndFillSample(&sample);
    if (FAILED(hr)) return hr;

    if (pToken) {
        sample->SetUnknown(MFSampleExtension_Token, pToken);
    }
    return m_eventQueue->QueueEventParamUnk(MEMediaSample, GUID_NULL, S_OK, sample.Get());
}

// IMFMediaStream2
STDMETHODIMP FrameVCamMediaStream::SetStreamState(MF_STREAM_STATE streamState) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire) || !m_eventQueue) return MF_E_SHUTDOWN;
    if (m_state.load(std::memory_order_acquire) == streamState) return S_OK;
    m_state.store(streamState, std::memory_order_release);
    if (streamState == MF_STREAM_STATE_RUNNING) {
        PROPVARIANT var{};
        var.vt = VT_I8;
        var.hVal.QuadPart = MFGetSystemTime();
        return m_eventQueue->QueueEventParamVar(MEStreamStarted, GUID_NULL, S_OK, &var);
    }
    if (streamState == MF_STREAM_STATE_PAUSED) {
        return m_eventQueue->QueueEventParamVar(MEStreamPaused, GUID_NULL, S_OK, nullptr);
    }
    return m_eventQueue->QueueEventParamVar(MEStreamStopped, GUID_NULL, S_OK, nullptr);
}

STDMETHODIMP FrameVCamMediaStream::GetStreamState(MF_STREAM_STATE* streamState) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;
    if (!streamState) return E_POINTER;
    *streamState = m_state.load(std::memory_order_acquire);
    return S_OK;
}

// IMFGetService
STDMETHODIMP FrameVCamMediaStream::GetService(REFGUID guidService, REFIID riid, LPVOID* ppvObject) {
    if (!ppvObject) return E_POINTER;
    *ppvObject = nullptr;
    if (guidService == GUID_NULL) {
        return QueryInterface(riid, ppvObject);
    }
    return MF_E_UNSUPPORTED_SERVICE;
}

// IKsControl
STDMETHODIMP FrameVCamMediaStream::KsProperty(PKSPROPERTY, ULONG, LPVOID, ULONG, ULONG* BytesReturned) {
    if (BytesReturned) *BytesReturned = 0;
    return HRESULT_FROM_WIN32(ERROR_SET_NOT_FOUND);
}

STDMETHODIMP FrameVCamMediaStream::KsMethod(PKSMETHOD, ULONG, LPVOID, ULONG, ULONG* BytesReturned) {
    if (BytesReturned) *BytesReturned = 0;
    return HRESULT_FROM_WIN32(ERROR_SET_NOT_FOUND);
}

STDMETHODIMP FrameVCamMediaStream::KsEvent(PKSEVENT, ULONG, LPVOID, ULONG, ULONG* BytesReturned) {
    if (BytesReturned) *BytesReturned = 0;
    return HRESULT_FROM_WIN32(ERROR_SET_NOT_FOUND);
}

} // namespace vcam_mf
