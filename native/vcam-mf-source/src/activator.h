#pragma once

#include <windows.h>
#include <mfapi.h>
#include <mfidl.h>
#include <wrl/client.h>
#include <wrl/implements.h>

#include <mutex>

#include "media_source.h"

namespace vcam_mf {

class FrameVCamActivator final
    : public Microsoft::WRL::RuntimeClass<
          Microsoft::WRL::RuntimeClassFlags<Microsoft::WRL::ClassicCom>,
          Microsoft::WRL::ChainInterfaces<IMFActivate, IMFAttributes>> {
public:
    FrameVCamActivator();
    ~FrameVCamActivator() override;

    HRESULT Initialize();

    // IMFActivate
    STDMETHOD(ActivateObject)(REFIID riid, void** ppv) override;
    STDMETHOD(ShutdownObject)() override;
    STDMETHOD(DetachObject)() override;

    // IMFAttributes (delegated to internal MF attribute store)
    STDMETHOD(GetItem)(REFGUID guidKey, PROPVARIANT* pValue) override;
    STDMETHOD(GetItemType)(REFGUID guidKey, MF_ATTRIBUTE_TYPE* pType) override;
    STDMETHOD(CompareItem)(REFGUID guidKey, REFPROPVARIANT Value, BOOL* pbResult) override;
    STDMETHOD(Compare)(IMFAttributes* pTheirs, MF_ATTRIBUTES_MATCH_TYPE MatchType, BOOL* pbResult) override;
    STDMETHOD(GetUINT32)(REFGUID guidKey, UINT32* punValue) override;
    STDMETHOD(GetUINT64)(REFGUID guidKey, UINT64* punValue) override;
    STDMETHOD(GetDouble)(REFGUID guidKey, double* pfValue) override;
    STDMETHOD(GetGUID)(REFGUID guidKey, GUID* pguidValue) override;
    STDMETHOD(GetStringLength)(REFGUID guidKey, UINT32* pcchLength) override;
    STDMETHOD(GetString)(REFGUID guidKey, LPWSTR pwszValue, UINT32 cchBufSize, UINT32* pcchLength) override;
    STDMETHOD(GetAllocatedString)(REFGUID guidKey, LPWSTR* ppwszValue, UINT32* pcchLength) override;
    STDMETHOD(GetBlobSize)(REFGUID guidKey, UINT32* pcbBlobSize) override;
    STDMETHOD(GetBlob)(REFGUID guidKey, UINT8* pBuf, UINT32 cbBufSize, UINT32* pcbBlobSize) override;
    STDMETHOD(GetAllocatedBlob)(REFGUID guidKey, UINT8** ppBuf, UINT32* pcbSize) override;
    STDMETHOD(GetUnknown)(REFGUID guidKey, REFIID riid, LPVOID* ppv) override;
    STDMETHOD(SetItem)(REFGUID guidKey, REFPROPVARIANT Value) override;
    STDMETHOD(DeleteItem)(REFGUID guidKey) override;
    STDMETHOD(DeleteAllItems)() override;
    STDMETHOD(SetUINT32)(REFGUID guidKey, UINT32 unValue) override;
    STDMETHOD(SetUINT64)(REFGUID guidKey, UINT64 unValue) override;
    STDMETHOD(SetDouble)(REFGUID guidKey, double fValue) override;
    STDMETHOD(SetGUID)(REFGUID guidKey, REFGUID guidValue) override;
    STDMETHOD(SetString)(REFGUID guidKey, LPCWSTR wszValue) override;
    STDMETHOD(SetBlob)(REFGUID guidKey, const UINT8* pBuf, UINT32 cbBufSize) override;
    STDMETHOD(SetUnknown)(REFGUID guidKey, IUnknown* pUnknown) override;
    STDMETHOD(LockStore)() override;
    STDMETHOD(UnlockStore)() override;
    STDMETHOD(GetCount)(UINT32* pcItems) override;
    STDMETHOD(GetItemByIndex)(UINT32 unIndex, GUID* pguidKey, PROPVARIANT* pValue) override;
    STDMETHOD(CopyAllItems)(IMFAttributes* pDest) override;

private:
    std::mutex m_lock;
    Microsoft::WRL::ComPtr<IMFAttributes> m_attrs;
    Microsoft::WRL::ComPtr<FrameVCamMediaSource> m_source;
};

} // namespace vcam_mf
