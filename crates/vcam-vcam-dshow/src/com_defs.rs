//! Exact Windows COM & DirectShow ABI definitions (GUIDs, structs, vtables, Win32 FFI).
//!
//! Covers IUnknown, IClassFactory, IPersist, IMediaFilter, IBaseFilter, IAMFilterMiscFlags,
//! IPin, IEnumPins, IEnumMediaTypes, IAMStreamConfig, IKsPropertySet, IMemInputPin,
//! IMemAllocator, IMediaSample, and IFilterMapper2 — zero external SDK bloat.

#![cfg(windows)]
#![allow(non_snake_case, non_camel_case_types, dead_code)]

use std::ffi::c_void;

pub type HRESULT = i32;
pub type BOOL = i32;
pub type DWORD = u32;
pub type LONG = i32;
pub type ULONG = u32;
pub type WORD = u16;
pub type REFERENCE_TIME = i64;
pub type HINSTANCE = *mut c_void;
pub type HKEY = *mut c_void;

pub const S_OK: HRESULT = 0;
pub const S_FALSE: HRESULT = 1;
pub const VFW_S_CANT_CUE: HRESULT = 0x0004_0268;
pub const E_NOTIMPL: HRESULT = 0x8000_4001u32 as i32;
pub const E_NOINTERFACE: HRESULT = 0x8000_4002u32 as i32;
pub const E_POINTER: HRESULT = 0x8000_4003u32 as i32;
pub const E_FAIL: HRESULT = 0x8000_4005u32 as i32;
pub const E_INVALIDARG: HRESULT = 0x8007_0057u32 as i32;
pub const E_OUTOFMEMORY: HRESULT = 0x8007_000Eu32 as i32;
pub const CLASS_E_CLASSNOTAVAILABLE: HRESULT = 0x8004_0111u32 as i32;
pub const CLASS_E_NOAGGREGATION: HRESULT = 0x8004_0110u32 as i32;
pub const VFW_E_NOT_CONNECTED: HRESULT = 0x8004_0209u32 as i32;
pub const VFW_E_NO_ALLOCATOR: HRESULT = 0x8004_020Au32 as i32;
pub const VFW_E_ALREADY_CONNECTED: HRESULT = 0x8004_0204u32 as i32;
pub const VFW_E_TYPE_NOT_ACCEPTED: HRESULT = 0x8004_022Au32 as i32;
pub const VFW_E_NO_ACCEPTABLE_TYPES: HRESULT = 0x8004_0207u32 as i32;
pub const VFW_E_NOT_STOPPED: HRESULT = 0x8004_0224u32 as i32;
pub const VFW_E_WRONG_STATE: HRESULT = 0x8004_0227u32 as i32;
pub const VFW_E_NOT_FOUND: HRESULT = 0x8004_0216u32 as i32;
pub const E_PROP_SET_UNSUPPORTED: HRESULT = 0x8007_0492u32 as i32;
pub const E_PROP_ID_UNSUPPORTED: HRESULT = 0x8007_0490u32 as i32;
pub const COINIT_MULTITHREADED: DWORD = 0;

pub const TRUE: BOOL = 1;
pub const FALSE: BOOL = 0;

pub const PINDIR_INPUT: i32 = 0;
pub const PINDIR_OUTPUT: i32 = 1;

pub const STATE_STOPPED: i32 = 0;
pub const STATE_PAUSED: i32 = 1;
pub const STATE_RUNNING: i32 = 2;

pub const AM_FILTER_MISC_FLAGS_IS_SOURCE: ULONG = 0x0000_0002;
pub const AMPROPERTY_PIN_CATEGORY: DWORD = 0;
pub const KSPROPERTY_SUPPORT_GET: DWORD = 1;

pub const MERIT_DO_NOT_USE: DWORD = 0x0020_0000;
pub const REG_PINFLAG_B_OUTPUT: DWORD = 0x08;
pub const CLSCTX_INPROC_SERVER: DWORD = 1;

#[repr(C)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct GUID {
    pub data1: u32,
    pub data2: u16,
    pub data3: u16,
    pub data4: [u8; 8],
}

impl GUID {
    pub const fn from_values(d1: u32, d2: u16, d3: u16, d4: [u8; 8]) -> Self {
        Self {
            data1: d1,
            data2: d2,
            data3: d3,
            data4: d4,
        }
    }
}

/// Unique COM CLSID for FrameVCam Virtual Camera: `{7C4E9B21-6F3A-4D88-B9E2-5A1D3F8E4C01}`.
/// Preserved identically across brand updates so re-registration updates FriendlyName in-place with zero ghost devices.
pub const CLSID_VCAM_VIRTUAL_CAMERA: GUID = GUID::from_values(
    0x7C4E_9B21,
    0x6F3A,
    0x4D88,
    [0xB9, 0xE2, 0x5A, 0x1D, 0x3F, 0x8E, 0x4C, 0x01],
);
pub const CLSID_VCAM_VIRTUAL_CAMERA_STR: &str = "{7C4E9B21-6F3A-4D88-B9E2-5A1D3F8E4C01}";
pub const VCAM_FRIENDLY_NAME: &str = "FrameVCam";

// Standard COM & DirectShow IIDs / CLSIDs / Media Types
pub const IID_IUNKNOWN: GUID =
    GUID::from_values(0x0000_0000, 0x0000, 0x0000, [0xC0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x46]);
pub const IID_ICLASSFACTORY: GUID =
    GUID::from_values(0x0000_0001, 0x0000, 0x0000, [0xC0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x46]);
pub const IID_IPERSIST: GUID =
    GUID::from_values(0x0000_010C, 0x0000, 0x0000, [0xC0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x46]);
pub const IID_IMEDIAFILTER: GUID =
    GUID::from_values(0x56A8_6899, 0x0AD4, 0x11CE, [0xB0, 0x3A, 0x00, 0x20, 0xAF, 0x0B, 0xA7, 0x70]);
pub const IID_IBASEFILTER: GUID =
    GUID::from_values(0x56A8_6895, 0x0AD4, 0x11CE, [0xB0, 0x3A, 0x00, 0x20, 0xAF, 0x0B, 0xA7, 0x70]);
pub const IID_IAMFILTERMISCFLAGS: GUID =
    GUID::from_values(0x2DD7_4950, 0xA890, 0x11D1, [0xAB, 0xE8, 0x00, 0xA0, 0xC9, 0x05, 0xF3, 0x75]);
pub const IID_IPIN: GUID =
    GUID::from_values(0x56A8_6891, 0x0AD4, 0x11CE, [0xB0, 0x3A, 0x00, 0x20, 0xAF, 0x0B, 0xA7, 0x70]);
pub const IID_IENUMPINS: GUID =
    GUID::from_values(0x56A8_6892, 0x0AD4, 0x11CE, [0xB0, 0x3A, 0x00, 0x20, 0xAF, 0x0B, 0xA7, 0x70]);
pub const IID_IENUMMEDIATYPES: GUID =
    GUID::from_values(0x89C3_1040, 0x846B, 0x11CE, [0x97, 0xD3, 0x00, 0xAA, 0x00, 0x55, 0x59, 0x5A]);
pub const IID_IAMSTREAMCONFIG: GUID =
    GUID::from_values(0xC6E1_3340, 0x30AC, 0x11D0, [0xA1, 0x8C, 0x00, 0xA0, 0xC9, 0x11, 0x89, 0x56]);
pub const IID_IKSPROPERTYSET: GUID =
    GUID::from_values(0x31EF_AC30, 0x515C, 0x11D0, [0xA9, 0xAA, 0x00, 0xAA, 0x00, 0x61, 0xBE, 0x93]);
pub const IID_IMEMINPUTPIN: GUID =
    GUID::from_values(0x56A8_689D, 0x0AD4, 0x11CE, [0xB0, 0x3A, 0x00, 0x20, 0xAF, 0x0B, 0xA7, 0x70]);
pub const IID_IMEMALLOCATOR: GUID =
    GUID::from_values(0x56A8_689C, 0x0AD4, 0x11CE, [0xB0, 0x3A, 0x00, 0x20, 0xAF, 0x0B, 0xA7, 0x70]);
pub const CLSID_MEMORY_ALLOCATOR: GUID =
    GUID::from_values(0x1E65_1CC0, 0xB199, 0x11D0, [0x82, 0x12, 0x00, 0xC0, 0x4F, 0xC3, 0x2C, 0x45]);
pub const IID_IREFERENCECLOCK: GUID =
    GUID::from_values(0x56A8_6897, 0x0AD4, 0x11CE, [0xB0, 0x3A, 0x00, 0x20, 0xAF, 0x0B, 0xA7, 0x70]);
pub const IID_IFILTERMAPPER2: GUID =
    GUID::from_values(0xB79B_B0B0, 0x33C1, 0x11D1, [0xAB, 0xE1, 0x00, 0xA0, 0xC9, 0x05, 0xF3, 0x75]);
pub const CLSID_FILTERMAPPER2: GUID =
    GUID::from_values(0xCDA4_2200, 0xBD88, 0x11D0, [0xBD, 0x4E, 0x00, 0xA0, 0xC9, 0x11, 0xCE, 0x86]);
pub const CLSID_VIDEO_INPUT_DEVICE_CATEGORY: GUID =
    GUID::from_values(0x860B_B310, 0x5D01, 0x11D0, [0xBD, 0x3B, 0x00, 0xA0, 0xC9, 0x11, 0xCE, 0x86]);

pub const AMPROPSETID_PIN: GUID =
    GUID::from_values(0x9B00_F101, 0x1567, 0x11D1, [0xB3, 0xF1, 0x00, 0xAA, 0x00, 0x37, 0x61, 0xC5]);
pub const PIN_CATEGORY_CAPTURE: GUID =
    GUID::from_values(0xFB6C_4281, 0x0353, 0x11D1, [0x90, 0x5F, 0x00, 0x00, 0xC0, 0xCC, 0x16, 0xBA]);

pub const MEDIATYPE_VIDEO: GUID =
    GUID::from_values(0x7364_6976, 0x0000, 0x0010, [0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71]);
pub const MEDIASUBTYPE_NV12: GUID =
    GUID::from_values(0x3231_564E, 0x0000, 0x0010, [0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71]);
pub const MEDIASUBTYPE_YUY2: GUID =
    GUID::from_values(0x3259_5559, 0x0000, 0x0010, [0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71]);
pub const MEDIASUBTYPE_I420: GUID =
    GUID::from_values(0x3032_3449, 0x0000, 0x0010, [0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71]);
pub const MEDIASUBTYPE_RGB24: GUID =
    GUID::from_values(0xE436_EB7D, 0x524F, 0x11CE, [0x9F, 0x53, 0x00, 0x20, 0xAF, 0x0B, 0xA7, 0x70]);
pub const MEDIASUBTYPE_RGB32: GUID =
    GUID::from_values(0xE436_EB7E, 0x524F, 0x11CE, [0x9F, 0x53, 0x00, 0x20, 0xAF, 0x0B, 0xA7, 0x70]);
pub const FORMAT_VIDEOINFO: GUID =
    GUID::from_values(0x0558_9F80, 0xC356, 0x11CE, [0xBF, 0x01, 0x00, 0xAA, 0x00, 0x55, 0x59, 0x5A]);
pub const FORMAT_VIDEOINFO2: GUID =
    GUID::from_values(0xF72A_76A0, 0xEB0A, 0x11D0, [0xAC, 0xE4, 0x00, 0x00, 0xC0, 0xCC, 0x16, 0xBA]);
pub const GUID_NULL: GUID = GUID::from_values(0, 0, 0, [0; 8]);

pub const FOURCC_NV12: DWORD = u32::from_le_bytes(*b"NV12");
pub const FOURCC_YUY2: DWORD = u32::from_le_bytes(*b"YUY2");
pub const FOURCC_I420: DWORD = u32::from_le_bytes(*b"I420");
pub const BI_RGB: DWORD = 0;

// ---------------------------------------------------------------------------
// DirectShow Data Structures
// ---------------------------------------------------------------------------
#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
pub struct RECT {
    pub left: LONG,
    pub top: LONG,
    pub right: LONG,
    pub bottom: LONG,
}

#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
pub struct SIZE {
    pub cx: LONG,
    pub cy: LONG,
}

#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
pub struct BITMAPINFOHEADER {
    pub biSize: DWORD,
    pub biWidth: LONG,
    pub biHeight: LONG,
    pub biPlanes: WORD,
    pub biBitCount: WORD,
    pub biCompression: DWORD,
    pub biSizeImage: DWORD,
    pub biXPelsPerMeter: LONG,
    pub biYPelsPerMeter: LONG,
    pub biClrUsed: DWORD,
    pub biClrImportant: DWORD,
}

#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
pub struct VIDEOINFOHEADER {
    pub rcSource: RECT,
    pub rcTarget: RECT,
    pub dwBitRate: DWORD,
    pub dwBitErrorRate: DWORD,
    pub AvgTimePerFrame: REFERENCE_TIME,
    pub bmiHeader: BITMAPINFOHEADER,
}

#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
pub struct VIDEOINFOHEADER2 {
    pub rcSource: RECT,
    pub rcTarget: RECT,
    pub dwBitRate: DWORD,
    pub dwBitErrorRate: DWORD,
    pub AvgTimePerFrame: REFERENCE_TIME,
    pub dwInterlaceFlags: DWORD,
    pub dwCopyProtectFlags: DWORD,
    pub dwPictAspectRatioX: DWORD,
    pub dwPictAspectRatioY: DWORD,
    pub dwControlFlags: DWORD,
    pub dwReserved2: DWORD,
    pub bmiHeader: BITMAPINFOHEADER,
}

#[repr(C)]
#[derive(Debug, Clone, Copy)]
pub struct AM_MEDIA_TYPE {
    pub majortype: GUID,
    pub subtype: GUID,
    pub bFixedSizeSamples: BOOL,
    pub bTemporalCompression: BOOL,
    pub lSampleSize: ULONG,
    pub formattype: GUID,
    pub pUnk: *mut c_void,
    pub cbFormat: ULONG,
    pub pbFormat: *mut u8,
}

#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
pub struct VIDEO_STREAM_CONFIG_CAPS {
    pub guid: GUID,
    pub VideoStandard: ULONG,
    pub InputSize: SIZE,
    pub MinCroppingSize: SIZE,
    pub MaxCroppingSize: SIZE,
    pub CropGranularityX: i32,
    pub CropGranularityY: i32,
    pub CropAlignX: i32,
    pub CropAlignY: i32,
    pub MinOutputSize: SIZE,
    pub MaxOutputSize: SIZE,
    pub OutputGranularityX: i32,
    pub OutputGranularityY: i32,
    pub StretchTapsX: i32,
    pub StretchTapsY: i32,
    pub ShrinkTapsX: i32,
    pub ShrinkTapsY: i32,
    pub MinFrameInterval: REFERENCE_TIME,
    pub MaxFrameInterval: REFERENCE_TIME,
    pub MinBitsPerSecond: LONG,
    pub MaxBitsPerSecond: LONG,
}

impl Default for GUID {
    fn default() -> Self {
        GUID_NULL
    }
}

#[repr(C)]
pub struct FILTER_INFO {
    pub achName: [u16; 128],
    pub pGraph: *mut c_void,
}

#[repr(C)]
pub struct PIN_INFO {
    pub pFilter: *mut c_void,
    pub dir: i32,
    pub achName: [u16; 128],
}

#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
pub struct ALLOCATOR_PROPERTIES {
    pub cBuffers: LONG,
    pub cbBuffer: LONG,
    pub cbAlign: LONG,
    pub cbPrefix: LONG,
}

#[repr(C)]
pub struct REGPINTYPES {
    pub clsMajorType: *const GUID,
    pub clsMinorType: *const GUID,
}

#[repr(C)]
pub struct REGFILTERPINS2 {
    pub dwFlags: DWORD,
    pub cInstances: u32,
    pub nMediaTypes: u32,
    pub lpMediaType: *const REGPINTYPES,
    pub nMediums: u32,
    pub lpMedium: *const c_void,
    pub clsPinCategory: *const GUID,
}

#[repr(C)]
pub struct REGFILTER2 {
    pub dwVersion: DWORD,
    pub dwMerit: DWORD,
    pub cPins2: ULONG,
    pub rgPins2: *const REGFILTERPINS2,
}

// ---------------------------------------------------------------------------
// COM Interface VTables (Standard Windows C++ ABI order)
// ---------------------------------------------------------------------------
#[repr(C)]
pub struct IUnknownVtbl {
    pub QueryInterface: unsafe extern "system" fn(*mut c_void, *const GUID, *mut *mut c_void) -> HRESULT,
    pub AddRef: unsafe extern "system" fn(*mut c_void) -> ULONG,
    pub Release: unsafe extern "system" fn(*mut c_void) -> ULONG,
}

#[repr(C)]
pub struct IClassFactoryVtbl {
    pub base: IUnknownVtbl,
    pub CreateInstance:
        unsafe extern "system" fn(*mut c_void, *mut c_void, *const GUID, *mut *mut c_void) -> HRESULT,
    pub LockServer: unsafe extern "system" fn(*mut c_void, BOOL) -> HRESULT,
}

#[repr(C)]
pub struct IBaseFilterVtbl {
    pub base: IUnknownVtbl,
    // IPersist
    pub GetClassID: unsafe extern "system" fn(*mut c_void, *mut GUID) -> HRESULT,
    // IMediaFilter
    pub Stop: unsafe extern "system" fn(*mut c_void) -> HRESULT,
    pub Pause: unsafe extern "system" fn(*mut c_void) -> HRESULT,
    pub Run: unsafe extern "system" fn(*mut c_void, REFERENCE_TIME) -> HRESULT,
    pub GetState: unsafe extern "system" fn(*mut c_void, DWORD, *mut i32) -> HRESULT,
    pub SetSyncSource: unsafe extern "system" fn(*mut c_void, *mut c_void) -> HRESULT,
    pub GetSyncSource: unsafe extern "system" fn(*mut c_void, *mut *mut c_void) -> HRESULT,
    // IBaseFilter
    pub EnumPins: unsafe extern "system" fn(*mut c_void, *mut *mut c_void) -> HRESULT,
    pub FindPin: unsafe extern "system" fn(*mut c_void, *const u16, *mut *mut c_void) -> HRESULT,
    pub QueryFilterInfo: unsafe extern "system" fn(*mut c_void, *mut FILTER_INFO) -> HRESULT,
    pub JoinFilterGraph: unsafe extern "system" fn(*mut c_void, *mut c_void, *const u16) -> HRESULT,
    pub QueryVendorInfo: unsafe extern "system" fn(*mut c_void, *mut *mut u16) -> HRESULT,
}

#[repr(C)]
pub struct IAMFilterMiscFlagsVtbl {
    pub base: IUnknownVtbl,
    pub GetMiscFlags: unsafe extern "system" fn(*mut c_void) -> ULONG,
}

#[repr(C)]
pub struct IPinVtbl {
    pub base: IUnknownVtbl,
    pub Connect: unsafe extern "system" fn(*mut c_void, *mut c_void, *const AM_MEDIA_TYPE) -> HRESULT,
    pub ReceiveConnection:
        unsafe extern "system" fn(*mut c_void, *mut c_void, *const AM_MEDIA_TYPE) -> HRESULT,
    pub Disconnect: unsafe extern "system" fn(*mut c_void) -> HRESULT,
    pub ConnectedTo: unsafe extern "system" fn(*mut c_void, *mut *mut c_void) -> HRESULT,
    pub ConnectionMediaType: unsafe extern "system" fn(*mut c_void, *mut AM_MEDIA_TYPE) -> HRESULT,
    pub QueryPinInfo: unsafe extern "system" fn(*mut c_void, *mut PIN_INFO) -> HRESULT,
    pub QueryDirection: unsafe extern "system" fn(*mut c_void, *mut i32) -> HRESULT,
    pub QueryId: unsafe extern "system" fn(*mut c_void, *mut *mut u16) -> HRESULT,
    pub QueryAccept: unsafe extern "system" fn(*mut c_void, *const AM_MEDIA_TYPE) -> HRESULT,
    pub EnumMediaTypes: unsafe extern "system" fn(*mut c_void, *mut *mut c_void) -> HRESULT,
    pub QueryInternalConnections:
        unsafe extern "system" fn(*mut c_void, *mut *mut c_void, *mut ULONG) -> HRESULT,
    pub EndOfStream: unsafe extern "system" fn(*mut c_void) -> HRESULT,
    pub BeginFlush: unsafe extern "system" fn(*mut c_void) -> HRESULT,
    pub EndFlush: unsafe extern "system" fn(*mut c_void) -> HRESULT,
    pub NewSegment:
        unsafe extern "system" fn(*mut c_void, REFERENCE_TIME, REFERENCE_TIME, f64) -> HRESULT,
}

#[repr(C)]
pub struct IAMStreamConfigVtbl {
    pub base: IUnknownVtbl,
    pub SetFormat: unsafe extern "system" fn(*mut c_void, *const AM_MEDIA_TYPE) -> HRESULT,
    pub GetFormat: unsafe extern "system" fn(*mut c_void, *mut *mut AM_MEDIA_TYPE) -> HRESULT,
    pub GetNumberOfCapabilities:
        unsafe extern "system" fn(*mut c_void, *mut i32, *mut i32) -> HRESULT,
    pub GetStreamCaps: unsafe extern "system" fn(
        *mut c_void,
        i32,
        *mut *mut AM_MEDIA_TYPE,
        *mut u8,
    ) -> HRESULT,
}

#[repr(C)]
pub struct IKsPropertySetVtbl {
    pub base: IUnknownVtbl,
    pub Set: unsafe extern "system" fn(
        *mut c_void,
        *const GUID,
        DWORD,
        *mut c_void,
        DWORD,
        *mut c_void,
        DWORD,
    ) -> HRESULT,
    pub Get: unsafe extern "system" fn(
        *mut c_void,
        *const GUID,
        DWORD,
        *mut c_void,
        DWORD,
        *mut c_void,
        DWORD,
        *mut DWORD,
    ) -> HRESULT,
    pub QuerySupported:
        unsafe extern "system" fn(*mut c_void, *const GUID, DWORD, *mut DWORD) -> HRESULT,
}

#[repr(C)]
pub struct IEnumPinsVtbl {
    pub base: IUnknownVtbl,
    pub Next: unsafe extern "system" fn(*mut c_void, ULONG, *mut *mut c_void, *mut ULONG) -> HRESULT,
    pub Skip: unsafe extern "system" fn(*mut c_void, ULONG) -> HRESULT,
    pub Reset: unsafe extern "system" fn(*mut c_void) -> HRESULT,
    pub Clone: unsafe extern "system" fn(*mut c_void, *mut *mut c_void) -> HRESULT,
}

#[repr(C)]
pub struct IEnumMediaTypesVtbl {
    pub base: IUnknownVtbl,
    pub Next: unsafe extern "system" fn(
        *mut c_void,
        ULONG,
        *mut *mut AM_MEDIA_TYPE,
        *mut ULONG,
    ) -> HRESULT,
    pub Skip: unsafe extern "system" fn(*mut c_void, ULONG) -> HRESULT,
    pub Reset: unsafe extern "system" fn(*mut c_void) -> HRESULT,
    pub Clone: unsafe extern "system" fn(*mut c_void, *mut *mut c_void) -> HRESULT,
}

#[repr(C)]
pub struct IMemInputPinVtbl {
    pub base: IUnknownVtbl,
    pub GetAllocator: unsafe extern "system" fn(*mut c_void, *mut *mut c_void) -> HRESULT,
    pub NotifyAllocator: unsafe extern "system" fn(*mut c_void, *mut c_void, BOOL) -> HRESULT,
    pub GetAllocatorRequirements:
        unsafe extern "system" fn(*mut c_void, *mut ALLOCATOR_PROPERTIES) -> HRESULT,
    pub Receive: unsafe extern "system" fn(*mut c_void, *mut c_void) -> HRESULT,
    pub ReceiveMultiple:
        unsafe extern "system" fn(*mut c_void, *mut *mut c_void, LONG, *mut LONG) -> HRESULT,
    pub ReceiveCanBlock: unsafe extern "system" fn(*mut c_void) -> HRESULT,
}

#[repr(C)]
pub struct IMemAllocatorVtbl {
    pub base: IUnknownVtbl,
    pub SetProperties: unsafe extern "system" fn(
        *mut c_void,
        *const ALLOCATOR_PROPERTIES,
        *mut ALLOCATOR_PROPERTIES,
    ) -> HRESULT,
    pub GetProperties: unsafe extern "system" fn(*mut c_void, *mut ALLOCATOR_PROPERTIES) -> HRESULT,
    pub Commit: unsafe extern "system" fn(*mut c_void) -> HRESULT,
    pub Decommit: unsafe extern "system" fn(*mut c_void) -> HRESULT,
    pub GetBuffer: unsafe extern "system" fn(
        *mut c_void,
        *mut *mut c_void,
        *mut REFERENCE_TIME,
        *mut REFERENCE_TIME,
        DWORD,
    ) -> HRESULT,
    pub ReleaseBuffer: unsafe extern "system" fn(*mut c_void, *mut c_void) -> HRESULT,
}

#[repr(C)]
pub struct IMediaSampleVtbl {
    pub base: IUnknownVtbl,
    pub GetPointer: unsafe extern "system" fn(*mut c_void, *mut *mut u8) -> HRESULT,
    pub GetSize: unsafe extern "system" fn(*mut c_void) -> LONG,
    pub GetTime:
        unsafe extern "system" fn(*mut c_void, *mut REFERENCE_TIME, *mut REFERENCE_TIME) -> HRESULT,
    pub SetTime: unsafe extern "system" fn(
        *mut c_void,
        *const REFERENCE_TIME,
        *const REFERENCE_TIME,
    ) -> HRESULT,
    pub IsSyncPoint: unsafe extern "system" fn(*mut c_void) -> HRESULT,
    pub SetSyncPoint: unsafe extern "system" fn(*mut c_void, BOOL) -> HRESULT,
    pub IsPreroll: unsafe extern "system" fn(*mut c_void) -> HRESULT,
    pub SetPreroll: unsafe extern "system" fn(*mut c_void, BOOL) -> HRESULT,
    pub GetActualDataLength: unsafe extern "system" fn(*mut c_void) -> LONG,
    pub SetActualDataLength: unsafe extern "system" fn(*mut c_void, LONG) -> HRESULT,
    pub GetMediaType: unsafe extern "system" fn(*mut c_void, *mut *mut AM_MEDIA_TYPE) -> HRESULT,
    pub SetMediaType: unsafe extern "system" fn(*mut c_void, *const AM_MEDIA_TYPE) -> HRESULT,
    pub IsDiscontinuity: unsafe extern "system" fn(*mut c_void) -> HRESULT,
    pub SetDiscontinuity: unsafe extern "system" fn(*mut c_void, BOOL) -> HRESULT,
    pub GetMediaTime:
        unsafe extern "system" fn(*mut c_void, *mut i64, *mut i64) -> HRESULT,
    pub SetMediaTime: unsafe extern "system" fn(*mut c_void, *const i64, *const i64) -> HRESULT,
}

#[repr(C)]
pub struct IReferenceClockVtbl {
    pub base: IUnknownVtbl,
    pub GetTime: unsafe extern "system" fn(*mut c_void, *mut REFERENCE_TIME) -> HRESULT,
    pub AdviseTime: unsafe extern "system" fn(
        *mut c_void,
        REFERENCE_TIME,
        REFERENCE_TIME,
        usize,
        *mut usize,
    ) -> HRESULT,
    pub AdvisePeriodic: unsafe extern "system" fn(
        *mut c_void,
        REFERENCE_TIME,
        REFERENCE_TIME,
        usize,
        *mut usize,
    ) -> HRESULT,
    pub Unadvise: unsafe extern "system" fn(*mut c_void, usize) -> HRESULT,
}

#[repr(C)]
pub struct IFilterMapper2Vtbl {
    pub base: IUnknownVtbl,
    pub CreateCategory: unsafe extern "system" fn(*mut c_void, *const GUID, DWORD, *const u16) -> HRESULT,
    pub UnregisterFilter:
        unsafe extern "system" fn(*mut c_void, *const GUID, *const u16, *const GUID) -> HRESULT,
    pub RegisterFilter: unsafe extern "system" fn(
        *mut c_void,
        *const GUID,
        *const u16,
        *mut *mut c_void,
        *const GUID,
        *const u16,
        *const REGFILTER2,
    ) -> HRESULT,
}

// ---------------------------------------------------------------------------
// Win32 COM / Registry FFI
// ---------------------------------------------------------------------------
pub const HKEY_LOCAL_MACHINE: HKEY = 0x8000_0002usize as HKEY;
pub const KEY_WRITE: DWORD = 0x0002_0006;
pub const REG_SZ: DWORD = 1;
pub const REG_OPTION_NON_VOLATILE: DWORD = 0;

#[link(name = "ole32")]
extern "system" {
    pub fn CoTaskMemAlloc(cb: usize) -> *mut c_void;
    pub fn CoTaskMemFree(pv: *mut c_void);
    pub fn CoCreateInstance(
        rclsid: *const GUID,
        pUnkOuter: *mut c_void,
        dwClsContext: DWORD,
        riid: *const GUID,
        ppv: *mut *mut c_void,
    ) -> HRESULT;
    pub fn CoInitializeEx(pvReserved: *mut c_void, dwCoInit: DWORD) -> HRESULT;
    pub fn CoUninitialize();
}

#[link(name = "advapi32")]
extern "system" {
    pub fn RegCreateKeyExW(
        hKey: HKEY,
        lpSubKey: *const u16,
        Reserved: DWORD,
        lpClass: *const u16,
        dwOptions: DWORD,
        samDesired: DWORD,
        lpSecurityAttributes: *const c_void,
        phkResult: *mut HKEY,
        lpdwDisposition: *mut DWORD,
    ) -> LONG;
    pub fn RegSetValueExW(
        hKey: HKEY,
        lpValueName: *const u16,
        Reserved: DWORD,
        dwType: DWORD,
        lpData: *const u8,
        cbData: DWORD,
    ) -> LONG;
    pub fn RegDeleteTreeW(hKey: HKEY, lpSubKey: *const u16) -> LONG;
    pub fn RegCloseKey(hKey: HKEY) -> LONG;
}

#[link(name = "kernel32")]
extern "system" {
    pub fn GetModuleFileNameW(hModule: HINSTANCE, lpFilename: *mut u16, nSize: DWORD) -> DWORD;
}

pub fn to_wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

pub unsafe fn com_add_ref(obj: *mut c_void) {
    if !obj.is_null() {
        let vtbl = *(obj as *const *const IUnknownVtbl);
        ((*vtbl).AddRef)(obj);
    }
}

pub unsafe fn com_release(obj: *mut c_void) {
    if !obj.is_null() {
        let vtbl = *(obj as *const *const IUnknownVtbl);
        ((*vtbl).Release)(obj);
    }
}

pub unsafe fn alloc_co_wide_str(s: &str) -> *mut u16 {
    let wide = to_wide(s);
    let bytes = wide.len() * std::mem::size_of::<u16>();
    let ptr = CoTaskMemAlloc(bytes) as *mut u16;
    if !ptr.is_null() {
        std::ptr::copy_nonoverlapping(wide.as_ptr(), ptr, wide.len());
    }
    ptr
}

pub unsafe fn alloc_am_media_type(
    subtype: GUID,
    width: i32,
    height: i32,
    fps: u32,
) -> *mut AM_MEDIA_TYPE {
    alloc_am_media_type_ex(subtype, width, height, fps, false)
}

pub unsafe fn alloc_am_media_type_ex(
    subtype: GUID,
    width: i32,
    height: i32,
    fps: u32,
    top_down: bool,
) -> *mut AM_MEDIA_TYPE {
    let mt = CoTaskMemAlloc(std::mem::size_of::<AM_MEDIA_TYPE>()) as *mut AM_MEDIA_TYPE;
    if mt.is_null() {
        return std::ptr::null_mut();
    }
    let vih = CoTaskMemAlloc(std::mem::size_of::<VIDEOINFOHEADER>()) as *mut VIDEOINFOHEADER;
    if vih.is_null() {
        CoTaskMemFree(mt as *mut c_void);
        return std::ptr::null_mut();
    }
    fill_media_type_ex(mt, vih, subtype, width, height, fps, top_down);
    mt
}

pub unsafe fn fill_media_type(
    mt: *mut AM_MEDIA_TYPE,
    vih: *mut VIDEOINFOHEADER,
    subtype: GUID,
    width: i32,
    height: i32,
    fps: u32,
) {
    fill_media_type_ex(mt, vih, subtype, width, height, fps, false);
}

pub unsafe fn fill_media_type_ex(
    mt: *mut AM_MEDIA_TYPE,
    vih: *mut VIDEOINFOHEADER,
    subtype: GUID,
    width: i32,
    height: i32,
    fps: u32,
    top_down: bool,
) {
    let abs_h = height.abs();
    let (bit_count, compression, sample_size, is_rgb) = if subtype == MEDIASUBTYPE_NV12 {
        (12u16, FOURCC_NV12, (width as u32) * (abs_h as u32) * 3 / 2, false)
    } else if subtype == MEDIASUBTYPE_I420 {
        (12u16, FOURCC_I420, (width as u32) * (abs_h as u32) * 3 / 2, false)
    } else if subtype == MEDIASUBTYPE_YUY2 {
        (16u16, FOURCC_YUY2, (width as u32) * (abs_h as u32) * 2, false)
    } else if subtype == MEDIASUBTYPE_RGB32 {
        (32u16, BI_RGB, (width as u32) * (abs_h as u32) * 4, true)
    } else {
        (24u16, BI_RGB, (width as u32) * (abs_h as u32) * 3, true)
    };
    let bmi_height = if is_rgb && top_down { -abs_h } else { abs_h };
    let safe_fps = fps.max(1) as i64;
    let avg_time = 10_000_000 / safe_fps;

    *vih = VIDEOINFOHEADER {
        rcSource: RECT {
            left: 0,
            top: 0,
            right: width,
            bottom: abs_h,
        },
        rcTarget: RECT {
            left: 0,
            top: 0,
            right: width,
            bottom: abs_h,
        },
        dwBitRate: sample_size.saturating_mul(fps.max(1)).saturating_mul(8),
        dwBitErrorRate: 0,
        AvgTimePerFrame: avg_time,
        bmiHeader: BITMAPINFOHEADER {
            biSize: std::mem::size_of::<BITMAPINFOHEADER>() as DWORD,
            biWidth: width,
            biHeight: bmi_height,
            biPlanes: 1,
            biBitCount: bit_count,
            biCompression: compression,
            biSizeImage: sample_size,
            biXPelsPerMeter: 0,
            biYPelsPerMeter: 0,
            biClrUsed: 0,
            biClrImportant: 0,
        },
    };

    *mt = AM_MEDIA_TYPE {
        majortype: MEDIATYPE_VIDEO,
        subtype,
        bFixedSizeSamples: TRUE,
        bTemporalCompression: FALSE,
        lSampleSize: sample_size,
        formattype: FORMAT_VIDEOINFO,
        pUnk: std::ptr::null_mut(),
        cbFormat: std::mem::size_of::<VIDEOINFOHEADER>() as ULONG,
        pbFormat: vih as *mut u8,
    };
}

pub unsafe fn free_am_media_type(mt: *mut AM_MEDIA_TYPE) {
    if mt.is_null() {
        return;
    }
    if !(*mt).pbFormat.is_null() {
        CoTaskMemFree((*mt).pbFormat as *mut c_void);
    }
    if !(*mt).pUnk.is_null() {
        com_release((*mt).pUnk);
    }
    CoTaskMemFree(mt as *mut c_void);
}
