#include "media_source.h"
#include "guids.h"

#include <mfvirtualcamera.h>

using Microsoft::WRL::ComPtr;

namespace vcam_mf {

FrameVCamMediaSource::FrameVCamMediaSource()
    : m_lifeGate(std::make_shared<SourceLifetimeGate>()) {
    m_lifeGate->source = this;
    m_lifeGate->alive = true;
    DllAddRef();
}

FrameVCamMediaSource::~FrameVCamMediaSource() {
    Shutdown();
    DllRelease();
}

STDMETHODIMP_(ULONG) FrameVCamMediaSource::Release() {
    // Keep gate alive on stack across potential `delete this`, serializing last-release
    // against any concurrent FrameVCamMediaStream::GetMediaSource() QueryInterface call.
    auto gate = m_lifeGate;
    std::lock_guard<std::mutex> gateLock(gate->mutex);
    const ULONG remaining = BaseClass::Release();
    if (remaining == 0) {
        gate->alive = false;
        gate->source = nullptr;
    }
    return remaining;
}

HRESULT FrameVCamMediaSource::Initialize(IMFAttributes* pActivatorAttrs) {
    std::lock_guard<std::mutex> guard(m_lock);

    HRESULT hr = MFCreateEventQueue(&m_eventQueue);
    if (FAILED(hr)) return hr;

    hr = MFCreateAttributes(&m_sourceAttrs, 8);
    if (FAILED(hr)) return hr;

    m_sourceAttrs->SetGUID(MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE, MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE_VIDCAP_GUID);
    m_sourceAttrs->SetString(MF_DEVSOURCE_ATTRIBUTE_FRIENDLY_NAME, kFriendlyName);
    m_sourceAttrs->SetUINT32(MF_VIRTUALCAMERA_PROVIDE_ASSOCIATED_CAMERA_SOURCES, 0);

    if (pActivatorAttrs) {
        // Propagate symbolic link or friendly name passed in by FrameServer
        WCHAR symLink[1024]{};
        UINT32 len = 0;
        if (SUCCEEDED(pActivatorAttrs->GetString(
                MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE_VIDCAP_SYMBOLIC_LINK, symLink, _countof(symLink), &len)) && len > 0) {
            m_sourceAttrs->SetString(MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE_VIDCAP_SYMBOLIC_LINK, symLink);
        }
    }

    m_stream = Microsoft::WRL::Make<FrameVCamMediaStream>();
    if (!m_stream) return E_OUTOFMEMORY;

    hr = m_stream->Initialize(m_lifeGate, 0);
    if (FAILED(hr)) return hr;

    ComPtr<IMFStreamDescriptor> sd;
    hr = m_stream->GetStreamDescriptorPtr(&sd);
    if (FAILED(hr)) return hr;

    IMFStreamDescriptor* sds[1] = { sd.Get() };
    hr = MFCreatePresentationDescriptor(1, sds, &m_presDesc);
    if (FAILED(hr)) return hr;

    hr = m_presDesc->SelectStream(0);
    return hr;
}

// IMFMediaEventGenerator
STDMETHODIMP FrameVCamMediaSource::GetEvent(DWORD dwFlags, IMFMediaEvent** ppEvent) {
    ComPtr<IMFMediaEventQueue> q;
    {
        std::lock_guard<std::mutex> guard(m_lock);
        if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;
        q = m_eventQueue;
    }
    return q ? q->GetEvent(dwFlags, ppEvent) : MF_E_SHUTDOWN;
}

STDMETHODIMP FrameVCamMediaSource::BeginGetEvent(IMFAsyncCallback* pCallback, IUnknown* punkState) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire) || !m_eventQueue) return MF_E_SHUTDOWN;
    return m_eventQueue->BeginGetEvent(pCallback, punkState);
}

STDMETHODIMP FrameVCamMediaSource::EndGetEvent(IMFAsyncResult* pResult, IMFMediaEvent** ppEvent) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire) || !m_eventQueue) return MF_E_SHUTDOWN;
    return m_eventQueue->EndGetEvent(pResult, ppEvent);
}

STDMETHODIMP FrameVCamMediaSource::QueueEvent(
    MediaEventType met,
    REFGUID guidExtendedType,
    HRESULT hrStatus,
    const PROPVARIANT* pvValue
) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire) || !m_eventQueue) return MF_E_SHUTDOWN;
    return m_eventQueue->QueueEventParamVar(met, guidExtendedType, hrStatus, pvValue);
}

// IMFMediaSource
STDMETHODIMP FrameVCamMediaSource::GetCharacteristics(DWORD* pdwCharacteristics) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;
    if (!pdwCharacteristics) return E_POINTER;
    *pdwCharacteristics = MFMEDIASOURCE_IS_LIVE;
    return S_OK;
}

STDMETHODIMP FrameVCamMediaSource::CreatePresentationDescriptor(IMFPresentationDescriptor** ppPresentationDescriptor) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire) || !m_presDesc) return MF_E_SHUTDOWN;
    if (!ppPresentationDescriptor) return E_POINTER;
    return m_presDesc->Clone(ppPresentationDescriptor);
}

STDMETHODIMP FrameVCamMediaSource::Start(
    IMFPresentationDescriptor* pPresentationDescriptor,
    const GUID* pguidTimeFormat,
    const PROPVARIANT* pvarStartPosition
) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire) || !m_eventQueue || !m_stream) return MF_E_SHUTDOWN;
    if (!pPresentationDescriptor || !pvarStartPosition) return E_INVALIDARG;
    if (pguidTimeFormat && *pguidTimeFormat != GUID_NULL) return MF_E_UNSUPPORTED_TIME_FORMAT;

    BOOL selected = FALSE;
    ComPtr<IMFStreamDescriptor> sd;
    HRESULT hr = pPresentationDescriptor->GetStreamDescriptorByIndex(0, &selected, &sd);
    if (FAILED(hr)) return hr;

    if (selected && sd) {
        ComPtr<IMFMediaTypeHandler> handler;
        if (SUCCEEDED(sd->GetMediaTypeHandler(&handler)) && handler) {
            ComPtr<IMFMediaType> curType;
            if (SUCCEEDED(handler->GetCurrentMediaType(&curType)) && curType) {
                m_stream->ApplyMediaType(curType.Get());
            }
        }
    }

    PROPVARIANT startTime{};
    PropVariantInit(&startTime);
    if (pvarStartPosition->vt == VT_EMPTY) {
        startTime.vt = VT_I8;
        startTime.hVal.QuadPart = MFGetSystemTime();
    } else {
        PropVariantCopy(&startTime, pvarStartPosition);
    }

    hr = m_eventQueue->QueueEventParamVar(MESourceStarted, GUID_NULL, S_OK, &startTime);
    if (SUCCEEDED(hr) && selected) {
        const MediaEventType streamEvt = m_streamSelected ? MEUpdatedStream : MENewStream;
        m_streamSelected = true;
        ComPtr<IUnknown> unkStream;
        m_stream.As(&unkStream);
        hr = m_eventQueue->QueueEventParamUnk(streamEvt, GUID_NULL, S_OK, unkStream.Get());
        if (SUCCEEDED(hr)) {
            hr = m_stream->Start(&startTime);
        }
    }
    PropVariantClear(&startTime);
    return hr;
}

STDMETHODIMP FrameVCamMediaSource::Stop() {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire) || !m_eventQueue) return MF_E_SHUTDOWN;
    if (m_stream) {
        m_stream->Stop();
    }
    return m_eventQueue->QueueEventParamVar(MESourceStopped, GUID_NULL, S_OK, nullptr);
}

STDMETHODIMP FrameVCamMediaSource::Pause() {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;
    return MF_E_INVALID_STATE_TRANSITION;
}

STDMETHODIMP FrameVCamMediaSource::Shutdown() {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.exchange(true, std::memory_order_acq_rel)) {
        return S_OK;
    }
    if (m_stream) {
        m_stream->Shutdown();
        m_stream.Reset();
    }
    if (m_eventQueue) {
        m_eventQueue->Shutdown();
        m_eventQueue.Reset();
    }
    m_presDesc.Reset();
    m_sourceAttrs.Reset();
    return S_OK;
}

// IMFMediaSourceEx
STDMETHODIMP FrameVCamMediaSource::GetSourceAttributes(IMFAttributes** ppAttributes) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;
    if (!ppAttributes) return E_POINTER;
    *ppAttributes = m_sourceAttrs.Get();
    if (*ppAttributes) (*ppAttributes)->AddRef();
    return (*ppAttributes) ? S_OK : E_UNEXPECTED;
}

STDMETHODIMP FrameVCamMediaSource::GetStreamAttributes(DWORD dwStreamIdentifier, IMFAttributes** ppAttributes) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;
    if (!ppAttributes) return E_POINTER;
    if (dwStreamIdentifier != 0 || !m_stream) return MF_E_INVALIDSTREAMNUMBER;
    return m_stream->GetStreamAttributesPtr(ppAttributes);
}

STDMETHODIMP FrameVCamMediaSource::SetD3DManager(IUnknown* pManager) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;
    return m_stream ? m_stream->SetD3DManager(pManager) : E_UNEXPECTED;
}

// IMFGetService
STDMETHODIMP FrameVCamMediaSource::GetService(REFGUID guidService, REFIID riid, LPVOID* ppvObject) {
    if (!ppvObject) return E_POINTER;
    *ppvObject = nullptr;
    if (guidService == MF_MEDIASOURCE_SERVICE || guidService == GUID_NULL) {
        return QueryInterface(riid, ppvObject);
    }
    return MF_E_UNSUPPORTED_SERVICE;
}

// IKsControl
STDMETHODIMP FrameVCamMediaSource::KsProperty(PKSPROPERTY, ULONG, LPVOID, ULONG, ULONG* BytesReturned) {
    if (BytesReturned) *BytesReturned = 0;
    return HRESULT_FROM_WIN32(ERROR_SET_NOT_FOUND);
}

STDMETHODIMP FrameVCamMediaSource::KsMethod(PKSMETHOD, ULONG, LPVOID, ULONG, ULONG* BytesReturned) {
    if (BytesReturned) *BytesReturned = 0;
    return HRESULT_FROM_WIN32(ERROR_SET_NOT_FOUND);
}

STDMETHODIMP FrameVCamMediaSource::KsEvent(PKSEVENT, ULONG, LPVOID, ULONG, ULONG* BytesReturned) {
    if (BytesReturned) *BytesReturned = 0;
    return HRESULT_FROM_WIN32(ERROR_SET_NOT_FOUND);
}

// IMFSampleAllocatorControl
STDMETHODIMP FrameVCamMediaSource::SetDefaultAllocator(DWORD dwOutputStreamID, IUnknown* pAllocator) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;
    if (dwOutputStreamID != 0 || !m_stream) return MF_E_INVALIDSTREAMNUMBER;

    if (!pAllocator) {
        m_hasProvidedAllocator = false;
        return m_stream->SetAllocator(nullptr);
    }
    ComPtr<IMFVideoSampleAllocatorEx> alloc;
    HRESULT hr = pAllocator->QueryInterface(IID_PPV_ARGS(&alloc));
    if (FAILED(hr)) {
        return hr;
    }
    m_hasProvidedAllocator = true;
    return m_stream->SetAllocator(alloc.Get());
}

STDMETHODIMP FrameVCamMediaSource::GetAllocatorUsage(
    DWORD dwOutputStreamID,
    DWORD* pdwInputStreamID,
    MFSampleAllocatorUsage* peUsage
) {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_shutdown.load(std::memory_order_acquire)) return MF_E_SHUTDOWN;
    if (dwOutputStreamID != 0) return MF_E_INVALIDSTREAMNUMBER;
    if (!pdwInputStreamID || !peUsage) return E_POINTER;
    *pdwInputStreamID = 0;
    *peUsage = m_hasProvidedAllocator
        ? MFSampleAllocatorUsage_UsesProvidedAllocator
        : MFSampleAllocatorUsage_UsesCustomAllocator;
    return S_OK;
}

} // namespace vcam_mf
