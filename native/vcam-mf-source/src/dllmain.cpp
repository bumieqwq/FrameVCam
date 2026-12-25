#include <windows.h>
#include <shlwapi.h>
#include <wrl/client.h>
#include <wrl/implements.h>

#include <atomic>
#include <mutex>
#include <string>

#include "activator.h"
#include "guids.h"

namespace vcam_mf {

std::atomic<long> g_dllRefCount{ 0 };

namespace {
HMODULE g_hModule = nullptr;
std::mutex g_pathMutex;
std::wstring g_testShmPath;
} // namespace

std::wstring GetDefaultShmFilePath() {
    wchar_t buf[MAX_PATH]{};
    DWORD n = GetEnvironmentVariableW(L"ProgramData", buf, MAX_PATH);
    std::wstring base = (n > 0 && n < MAX_PATH) ? std::wstring(buf, n) : std::wstring(L"C:\\ProgramData");
    return base + kProgramDataShmRelPath;
}

std::wstring GetActiveShmFilePath() {
    std::lock_guard<std::mutex> guard(g_pathMutex);
    if (!g_testShmPath.empty()) {
        return g_testShmPath;
    }
    return GetDefaultShmFilePath();
}

void SetTestShmFilePath(const wchar_t* path) {
    std::lock_guard<std::mutex> guard(g_pathMutex);
    g_testShmPath = path ? std::wstring(path) : std::wstring();
}

class FrameVCamClassFactory final
    : public Microsoft::WRL::RuntimeClass<
          Microsoft::WRL::RuntimeClassFlags<Microsoft::WRL::ClassicCom>,
          IClassFactory> {
public:
    FrameVCamClassFactory() { DllAddRef(); }
    ~FrameVCamClassFactory() override { DllRelease(); }

    STDMETHOD(CreateInstance)(IUnknown* pUnkOuter, REFIID riid, void** ppvObject) override {
        if (!ppvObject) return E_POINTER;
        *ppvObject = nullptr;
        if (pUnkOuter) return CLASS_E_NOAGGREGATION;

        auto act = Microsoft::WRL::Make<FrameVCamActivator>();
        if (!act) return E_OUTOFMEMORY;
        HRESULT hr = act->Initialize();
        if (FAILED(hr)) return hr;
        return act->QueryInterface(riid, ppvObject);
    }

    STDMETHOD(LockServer)(BOOL fLock) override {
        if (fLock) {
            DllAddRef();
        } else {
            DllRelease();
        }
        return S_OK;
    }
};

} // namespace vcam_mf

BOOL APIENTRY DllMain(HMODULE hModule, DWORD ulReason, LPVOID) {
    if (ulReason == DLL_PROCESS_ATTACH) {
        vcam_mf::g_hModule = hModule;
        DisableThreadLibraryCalls(hModule);
    }
    return TRUE;
}

STDAPI DllCanUnloadNow() {
    return vcam_mf::g_dllRefCount.load(std::memory_order_acquire) == 0 ? S_OK : S_FALSE;
}

STDAPI DllGetClassObject(REFCLSID rclsid, REFIID riid, LPVOID* ppv) {
    if (!ppv) return E_POINTER;
    *ppv = nullptr;
    if (rclsid != vcam_mf::CLSID_FrameVCamMfSource) {
        return CLASS_E_CLASSNOTAVAILABLE;
    }
    auto factory = Microsoft::WRL::Make<vcam_mf::FrameVCamClassFactory>();
    if (!factory) return E_OUTOFMEMORY;
    return factory->QueryInterface(riid, ppv);
}

STDAPI DllRegisterServer() {
    wchar_t modulePath[MAX_PATH]{};
    DWORD len = GetModuleFileNameW(vcam_mf::g_hModule, modulePath, MAX_PATH);
    if (len == 0 || len >= MAX_PATH) {
        return HRESULT_FROM_WIN32(GetLastError());
    }

    const std::wstring clsidKey = std::wstring(L"SOFTWARE\\Classes\\CLSID\\") + vcam_mf::kClsidString;
    const std::wstring inprocKey = clsidKey + L"\\InprocServer32";

    HKEY hKey = nullptr;
    LSTATUS st = RegCreateKeyExW(HKEY_LOCAL_MACHINE, clsidKey.c_str(), 0, nullptr, 0, KEY_WRITE, nullptr, &hKey, nullptr);
    if (st != ERROR_SUCCESS) return HRESULT_FROM_WIN32(st);
    const std::wstring name = vcam_mf::kFriendlyName;
    RegSetValueExW(hKey, nullptr, 0, REG_SZ, reinterpret_cast<const BYTE*>(name.c_str()), static_cast<DWORD>((name.size() + 1) * sizeof(wchar_t)));
    RegCloseKey(hKey);

    st = RegCreateKeyExW(HKEY_LOCAL_MACHINE, inprocKey.c_str(), 0, nullptr, 0, KEY_WRITE, nullptr, &hKey, nullptr);
    if (st != ERROR_SUCCESS) return HRESULT_FROM_WIN32(st);
    RegSetValueExW(hKey, nullptr, 0, REG_SZ, reinterpret_cast<const BYTE*>(modulePath), static_cast<DWORD>((len + 1) * sizeof(wchar_t)));
    const wchar_t threadingModel[] = L"Both";
    RegSetValueExW(hKey, L"ThreadingModel", 0, REG_SZ, reinterpret_cast<const BYTE*>(threadingModel), sizeof(threadingModel));
    RegCloseKey(hKey);

    return S_OK;
}

STDAPI DllUnregisterServer() {
    const std::wstring clsidKey = std::wstring(L"SOFTWARE\\Classes\\CLSID\\") + vcam_mf::kClsidString;
    LSTATUS st = SHDeleteKeyW(HKEY_LOCAL_MACHINE, clsidKey.c_str());
    if (st == ERROR_FILE_NOT_FOUND || st == ERROR_PATH_NOT_FOUND) {
        return S_OK;
    }
    return HRESULT_FROM_WIN32(st);
}

extern "C" void __stdcall vcam_mf_set_shm_path_for_test(const wchar_t* path) {
    vcam_mf::SetTestShmFilePath(path);
}
