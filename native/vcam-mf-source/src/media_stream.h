#pragma once

#include <windows.h>
#include <objbase.h>
#include <d3d11.h>
#include <dxgi.h>
#include <mfapi.h>
#include <mferror.h>
#include <mfidl.h>
#include <ks.h>
#include <ksproxy.h>
#include <wrl/client.h>
#include <wrl/implements.h>

#include <atomic>
#include <cstdint>
#include <memory>
#include <mutex>
#include <vector>

#include "shm_abi.h"

namespace vcam_mf {

class FrameVCamMediaSource;
struct SourceLifetimeGate;

class FrameVCamMediaStream final
    : public Microsoft::WRL::RuntimeClass<
          Microsoft::WRL::RuntimeClassFlags<Microsoft::WRL::ClassicCom>,
          Microsoft::WRL::ChainInterfaces<IMFMediaStream2, IMFMediaStream, IMFMediaEventGenerator>,
          IMFGetService,
          IKsControl> {
public:
    FrameVCamMediaStream();
    ~FrameVCamMediaStream() override;

    HRESULT Initialize(std::shared_ptr<SourceLifetimeGate> parentGate, DWORD streamId);
    HRESULT Start(const PROPVARIANT* pvarStartPosition);
    HRESULT Stop();
    HRESULT Shutdown();
    HRESULT SetD3DManager(IUnknown* pManager);
    HRESULT SetAllocator(IMFVideoSampleAllocatorEx* pAllocator);
    HRESULT ApplyMediaType(IMFMediaType* pMediaType);
    HRESULT GetStreamDescriptorPtr(IMFStreamDescriptor** ppSD);
    HRESULT GetStreamAttributesPtr(IMFAttributes** ppAttrs);

    // IMFMediaEventGenerator
    STDMETHOD(GetEvent)(DWORD dwFlags, IMFMediaEvent** ppEvent) override;
    STDMETHOD(BeginGetEvent)(IMFAsyncCallback* pCallback, IUnknown* punkState) override;
    STDMETHOD(EndGetEvent)(IMFAsyncResult* pResult, IMFMediaEvent** ppEvent) override;
    STDMETHOD(QueueEvent)(MediaEventType met, REFGUID guidExtendedType, HRESULT hrStatus, const PROPVARIANT* pvValue) override;

    // IMFMediaStream
    STDMETHOD(GetMediaSource)(IMFMediaSource** ppMediaSource) override;
    STDMETHOD(GetStreamDescriptor)(IMFStreamDescriptor** ppStreamDescriptor) override;
    STDMETHOD(RequestSample)(IUnknown* pToken) override;

    // IMFMediaStream2
    STDMETHOD(SetStreamState)(MF_STREAM_STATE streamState) override;
    STDMETHOD(GetStreamState)(MF_STREAM_STATE* streamState) override;

    // IMFGetService
    STDMETHOD(GetService)(REFGUID guidService, REFIID riid, LPVOID* ppvObject) override;

    // IKsControl
    STDMETHOD(KsProperty)(PKSPROPERTY Property, ULONG PropertyLength, LPVOID PropertyData, ULONG DataLength, ULONG* BytesReturned) override;
    STDMETHOD(KsMethod)(PKSMETHOD Method, ULONG MethodLength, LPVOID MethodData, ULONG DataLength, ULONG* BytesReturned) override;
    STDMETHOD(KsEvent)(PKSEVENT Event, ULONG EventLength, LPVOID EventData, ULONG DataLength, ULONG* BytesReturned) override;

private:
    HRESULT CreateVideoMediaType(const GUID& subtype, uint32_t width, uint32_t height, uint32_t fps, IMFMediaType** ppType);
    HRESULT AllocateAndFillSample(IMFSample** ppSample);
    HRESULT FillDxgiTextureBuffer(IMFMediaBuffer* pBuf, const uint8_t* nv12Tight, uint32_t w, uint32_t h, bool isNv12);
    HRESULT FillCpuBuffer(IMFMediaBuffer* pBuf, const uint8_t* nv12Tight, uint32_t w, uint32_t h, bool isNv12);
    void ReleaseD3DResourcesLocked();

    std::mutex m_lock;
    std::shared_ptr<SourceLifetimeGate> m_parentGate;
    DWORD m_streamId = 0;
    std::atomic<bool> m_shutdown{ false };
    std::atomic<MF_STREAM_STATE> m_state{ MF_STREAM_STATE_STOPPED };

    Microsoft::WRL::ComPtr<IMFMediaEventQueue> m_eventQueue;
    Microsoft::WRL::ComPtr<IMFStreamDescriptor> m_streamDesc;
    Microsoft::WRL::ComPtr<IMFAttributes> m_streamAttrs;
    Microsoft::WRL::ComPtr<IMFDXGIDeviceManager> m_dxgiManager;
    Microsoft::WRL::ComPtr<IMFVideoSampleAllocatorEx> m_allocator;

    HANDLE m_dxgiDeviceHandle = nullptr;
    Microsoft::WRL::ComPtr<ID3D11Device> m_stagingDevice;
    Microsoft::WRL::ComPtr<ID3D11Texture2D> m_stagingTex;
    uint32_t m_stagingW = 0;
    uint32_t m_stagingH = 0;
    DXGI_FORMAT m_stagingFmt = DXGI_FORMAT_UNKNOWN;

    GUID m_subtype = MFVideoFormat_NV12;
    uint32_t m_width = 1920;
    uint32_t m_height = 1080;
    uint32_t m_fps = 60;
    LONGLONG m_lastSampleTime = 0;

    ShmRamReader m_shm;
    uint64_t m_lastShmSeq = 0;
    bool m_hasActiveFrame = false;
    uint32_t m_cachedSrcW = 0;
    uint32_t m_cachedSrcH = 0;
    uint32_t m_standbyW = 0;
    uint32_t m_standbyH = 0;
    uint64_t m_standbyTick = 0;
    std::vector<uint8_t> m_standbyBaseNv12;
    std::vector<uint8_t> m_shmScratch;
    std::vector<uint8_t> m_nv12Work;
    std::vector<uint8_t> m_dxgiResizeScratch;
};

} // namespace vcam_mf
