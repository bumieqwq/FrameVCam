#pragma once

#include <windows.h>
#include <objbase.h>
#include <mfapi.h>
#include <mferror.h>
#include <mfidl.h>
#include <ks.h>
#include <ksproxy.h>
#include <wrl/client.h>
#include <wrl/implements.h>

#include <atomic>
#include <memory>
#include <mutex>

#include "media_stream.h"

namespace vcam_mf {

class FrameVCamMediaSource;

// Thread-safe lifetime gate preventing FrameVCamMediaStream::GetMediaSource from
// resurrecting a dying FrameVCamMediaSource whose COM refcount has already reached 0.
struct SourceLifetimeGate {
    std::mutex mutex;
    FrameVCamMediaSource* source = nullptr;
    bool alive = false;
};

class FrameVCamMediaSource final
    : public Microsoft::WRL::RuntimeClass<
          Microsoft::WRL::RuntimeClassFlags<Microsoft::WRL::ClassicCom>,
          Microsoft::WRL::ChainInterfaces<IMFMediaSourceEx, IMFMediaSource, IMFMediaEventGenerator>,
          IMFGetService,
          IKsControl,
          IMFSampleAllocatorControl> {
public:
    using BaseClass = Microsoft::WRL::RuntimeClass<
        Microsoft::WRL::RuntimeClassFlags<Microsoft::WRL::ClassicCom>,
        Microsoft::WRL::ChainInterfaces<IMFMediaSourceEx, IMFMediaSource, IMFMediaEventGenerator>,
        IMFGetService,
        IKsControl,
        IMFSampleAllocatorControl>;

    FrameVCamMediaSource();
    ~FrameVCamMediaSource() override;

    STDMETHOD_(ULONG, Release)() override;

    HRESULT Initialize(IMFAttributes* pActivatorAttrs);

    // IMFMediaEventGenerator
    STDMETHOD(GetEvent)(DWORD dwFlags, IMFMediaEvent** ppEvent) override;
    STDMETHOD(BeginGetEvent)(IMFAsyncCallback* pCallback, IUnknown* punkState) override;
    STDMETHOD(EndGetEvent)(IMFAsyncResult* pResult, IMFMediaEvent** ppEvent) override;
    STDMETHOD(QueueEvent)(MediaEventType met, REFGUID guidExtendedType, HRESULT hrStatus, const PROPVARIANT* pvValue) override;

    // IMFMediaSource
    STDMETHOD(GetCharacteristics)(DWORD* pdwCharacteristics) override;
    STDMETHOD(CreatePresentationDescriptor)(IMFPresentationDescriptor** ppPresentationDescriptor) override;
    STDMETHOD(Start)(IMFPresentationDescriptor* pPresentationDescriptor, const GUID* pguidTimeFormat, const PROPVARIANT* pvarStartPosition) override;
    STDMETHOD(Stop)() override;
    STDMETHOD(Pause)() override;
    STDMETHOD(Shutdown)() override;

    // IMFMediaSourceEx
    STDMETHOD(GetSourceAttributes)(IMFAttributes** ppAttributes) override;
    STDMETHOD(GetStreamAttributes)(DWORD dwStreamIdentifier, IMFAttributes** ppAttributes) override;
    STDMETHOD(SetD3DManager)(IUnknown* pManager) override;

    // IMFGetService
    STDMETHOD(GetService)(REFGUID guidService, REFIID riid, LPVOID* ppvObject) override;

    // IKsControl
    STDMETHOD(KsProperty)(PKSPROPERTY Property, ULONG PropertyLength, LPVOID PropertyData, ULONG DataLength, ULONG* BytesReturned) override;
    STDMETHOD(KsMethod)(PKSMETHOD Method, ULONG MethodLength, LPVOID MethodData, ULONG DataLength, ULONG* BytesReturned) override;
    STDMETHOD(KsEvent)(PKSEVENT Event, ULONG EventLength, LPVOID EventData, ULONG DataLength, ULONG* BytesReturned) override;

    // IMFSampleAllocatorControl
    STDMETHOD(SetDefaultAllocator)(DWORD dwOutputStreamID, IUnknown* pAllocator) override;
    STDMETHOD(GetAllocatorUsage)(DWORD dwOutputStreamID, DWORD* pdwInputStreamID, MFSampleAllocatorUsage* peUsage) override;

private:
    std::mutex m_lock;
    std::shared_ptr<SourceLifetimeGate> m_lifeGate;
    std::atomic<bool> m_shutdown{ false };
    bool m_streamSelected = false;
    bool m_hasProvidedAllocator = false;

    Microsoft::WRL::ComPtr<IMFMediaEventQueue> m_eventQueue;
    Microsoft::WRL::ComPtr<IMFAttributes> m_sourceAttrs;
    Microsoft::WRL::ComPtr<IMFPresentationDescriptor> m_presDesc;
    Microsoft::WRL::ComPtr<FrameVCamMediaStream> m_stream;
};

} // namespace vcam_mf
