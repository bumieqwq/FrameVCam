#include "activator.h"
#include "guids.h"

namespace vcam_mf {

FrameVCamActivator::FrameVCamActivator() {
    DllAddRef();
}

FrameVCamActivator::~FrameVCamActivator() {
    DllRelease();
}

HRESULT FrameVCamActivator::Initialize() {
    HRESULT hr = MFCreateAttributes(&m_attrs, 8);
    if (FAILED(hr)) return hr;
    m_attrs->SetGUID(MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE, MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE_VIDCAP_GUID);
    m_attrs->SetString(MF_DEVSOURCE_ATTRIBUTE_FRIENDLY_NAME, kFriendlyName);
    return S_OK;
}

STDMETHODIMP FrameVCamActivator::ActivateObject(REFIID riid, void** ppv) {
    if (!ppv) return E_POINTER;
    *ppv = nullptr;
    std::lock_guard<std::mutex> guard(m_lock);
    if (!m_source) {
        auto src = Microsoft::WRL::Make<FrameVCamMediaSource>();
        if (!src) return E_OUTOFMEMORY;
        HRESULT hr = src->Initialize(m_attrs.Get());
        if (FAILED(hr)) return hr;
        m_source = src;
    }
    return m_source->QueryInterface(riid, ppv);
}

STDMETHODIMP FrameVCamActivator::ShutdownObject() {
    std::lock_guard<std::mutex> guard(m_lock);
    if (m_source) {
        m_source->Shutdown();
        m_source.Reset();
    }
    return S_OK;
}

STDMETHODIMP FrameVCamActivator::DetachObject() {
    std::lock_guard<std::mutex> guard(m_lock);
    m_source.Reset();
    return S_OK;
}

// IMFAttributes forwarding
STDMETHODIMP FrameVCamActivator::GetItem(REFGUID k, PROPVARIANT* v) { return m_attrs->GetItem(k, v); }
STDMETHODIMP FrameVCamActivator::GetItemType(REFGUID k, MF_ATTRIBUTE_TYPE* t) { return m_attrs->GetItemType(k, t); }
STDMETHODIMP FrameVCamActivator::CompareItem(REFGUID k, REFPROPVARIANT v, BOOL* r) { return m_attrs->CompareItem(k, v, r); }
STDMETHODIMP FrameVCamActivator::Compare(IMFAttributes* t, MF_ATTRIBUTES_MATCH_TYPE m, BOOL* r) { return m_attrs->Compare(t, m, r); }
STDMETHODIMP FrameVCamActivator::GetUINT32(REFGUID k, UINT32* v) { return m_attrs->GetUINT32(k, v); }
STDMETHODIMP FrameVCamActivator::GetUINT64(REFGUID k, UINT64* v) { return m_attrs->GetUINT64(k, v); }
STDMETHODIMP FrameVCamActivator::GetDouble(REFGUID k, double* v) { return m_attrs->GetDouble(k, v); }
STDMETHODIMP FrameVCamActivator::GetGUID(REFGUID k, GUID* v) { return m_attrs->GetGUID(k, v); }
STDMETHODIMP FrameVCamActivator::GetStringLength(REFGUID k, UINT32* l) { return m_attrs->GetStringLength(k, l); }
STDMETHODIMP FrameVCamActivator::GetString(REFGUID k, LPWSTR s, UINT32 b, UINT32* l) { return m_attrs->GetString(k, s, b, l); }
STDMETHODIMP FrameVCamActivator::GetAllocatedString(REFGUID k, LPWSTR* s, UINT32* l) { return m_attrs->GetAllocatedString(k, s, l); }
STDMETHODIMP FrameVCamActivator::GetBlobSize(REFGUID k, UINT32* s) { return m_attrs->GetBlobSize(k, s); }
STDMETHODIMP FrameVCamActivator::GetBlob(REFGUID k, UINT8* b, UINT32 s, UINT32* o) { return m_attrs->GetBlob(k, b, s, o); }
STDMETHODIMP FrameVCamActivator::GetAllocatedBlob(REFGUID k, UINT8** b, UINT32* s) { return m_attrs->GetAllocatedBlob(k, b, s); }
STDMETHODIMP FrameVCamActivator::GetUnknown(REFGUID k, REFIID riid, LPVOID* p) { return m_attrs->GetUnknown(k, riid, p); }
STDMETHODIMP FrameVCamActivator::SetItem(REFGUID k, REFPROPVARIANT v) { return m_attrs->SetItem(k, v); }
STDMETHODIMP FrameVCamActivator::DeleteItem(REFGUID k) { return m_attrs->DeleteItem(k); }
STDMETHODIMP FrameVCamActivator::DeleteAllItems() { return m_attrs->DeleteAllItems(); }
STDMETHODIMP FrameVCamActivator::SetUINT32(REFGUID k, UINT32 v) { return m_attrs->SetUINT32(k, v); }
STDMETHODIMP FrameVCamActivator::SetUINT64(REFGUID k, UINT64 v) { return m_attrs->SetUINT64(k, v); }
STDMETHODIMP FrameVCamActivator::SetDouble(REFGUID k, double v) { return m_attrs->SetDouble(k, v); }
STDMETHODIMP FrameVCamActivator::SetGUID(REFGUID k, REFGUID v) { return m_attrs->SetGUID(k, v); }
STDMETHODIMP FrameVCamActivator::SetString(REFGUID k, LPCWSTR v) { return m_attrs->SetString(k, v); }
STDMETHODIMP FrameVCamActivator::SetBlob(REFGUID k, const UINT8* b, UINT32 s) { return m_attrs->SetBlob(k, b, s); }
STDMETHODIMP FrameVCamActivator::SetUnknown(REFGUID k, IUnknown* u) { return m_attrs->SetUnknown(k, u); }
STDMETHODIMP FrameVCamActivator::LockStore() { return m_attrs->LockStore(); }
STDMETHODIMP FrameVCamActivator::UnlockStore() { return m_attrs->UnlockStore(); }
STDMETHODIMP FrameVCamActivator::GetCount(UINT32* c) { return m_attrs->GetCount(c); }
STDMETHODIMP FrameVCamActivator::GetItemByIndex(UINT32 i, GUID* k, PROPVARIANT* v) { return m_attrs->GetItemByIndex(i, k, v); }
STDMETHODIMP FrameVCamActivator::CopyAllItems(IMFAttributes* d) { return m_attrs->CopyAllItems(d); }

} // namespace vcam_mf
