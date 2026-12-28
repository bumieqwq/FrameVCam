# Third-Party Notices & Open-Source Attribution

FrameVCam (VCam) is licensed under the **GNU General Public License v3.0 (`GPL-3.0-or-later`)**; see [LICENSE](LICENSE) for the full license text.

This document lists upstream open-source projects whose interfaces, architecture, or assets are referenced, adapted, or redistributed in FrameVCam (VCam), along with modifications made by contributors and core runtime/build dependencies.

---

## 1. Referenced / Adapted Open-Source Projects & Modifications

| Upstream Project | License | VCam Location | Notes & Modifications |
| :--- | :--- | :--- | :--- |
| **OBS Studio** (`libobs` C ABI) | GPL-2.0-or-later | `crates/vcam-obs-plugin` | Referenced `libobs` plugin C ABI definitions and video frame conventions to implement a zero-Qt, pure-Rust dynamic library that resolves symbols from the host OBS process (OBS 28–32+), reads VCam's lock-free 3-slot shared-memory NV12 queue, and outputs `NULL` frames on disconnect to clear the view. |
| **OBS Studio** (`win-dshow/virtualcam-module`) | GPL-2.0-or-later | `crates/vcam-vcam-dshow` | Modeled on the DirectShow virtual camera COM source filter architecture and registration model; reimplemented in pure Rust as an independent 64/32-bit filter (`"FrameVCam"`) with a unique CLSID (`{7C4E9B21-6F3A-4D88-B9E2-5A1D3F8E4C01}`) to avoid conflicts with `OBS Virtual Camera`, adding full `DecideAllocator` compliance and native `NV12` / `YUY2` / `I420` / `RGB24` / `RGB32` support up to 4K60 & portrait `1080×1920`. |
| **smourier/VCamSample** (Simon Mourier) | MIT | `native/vcam-mf-source` | Architectural basis for FrameVCam's Windows 11 Media Foundation virtual camera COM source (`vcam_mf_source64.dll`, CLSID `{8D5FA032-7A4B-4E99-CAF3-6B2E409F5D02}`, `"FrameVCam (MF)"`). Stripped all Direct2D/DirectWrite/WIC drawing code, eliminated external WIL/NuGet dependencies, added 10 multi-resolution presets (up to 4K60 & portrait `1080×1920`) with aspect-preserving NV12 scaling, D3D11/CPU dual-path sample writing, pure-RAM cross-session `Global\VCamMfShmV1` (0 bytes disk write wear), a cached BT.601 NV12 SMPTE TV "NO SIGNAL" standby card, and hardened concurrency/lifetime safety (`m_stageBuf`, `SourceLifetimeGate`, atomic stream state). |
| **microsoft/Windows-Camera** (`Samples/VirtualCamera`) | MIT | `native/vcam-mf-source` | Referenced Microsoft's official Windows 11 `MFCreateVirtualCamera`, `IMFMediaSourceEx`, `IMFMediaStream2`, `IMFSampleAllocatorControl`, `MF_DEVICESTREAM_FRAMESERVER_SHARED`, and `MF_DEVICESTREAM_ATTRIBUTE_FRAMESOURCE_TYPES` specifications to ensure Windows Camera FrameServer & UWP app compliance. |
| **Google Material Symbols** (via Iconify) | Apache-2.0 | `assets/icons/manifest.json`, `desktop/`, `android/` | Synced as SVG via `scripts/sync_icons.py` and converted to Android `VectorDrawable` resources; colors and stroke sizing are adapted for VCam's dark UI themes. |
| **Android SDK Platform-Tools (`adb`)** | Apache-2.0 | Release bundle `vendor/adb/` | Fetched and SHA256-verified from official Google repositories via `scripts/fetch_adb.py` (Windows, macOS, and Linux) and minimally bundled for one-click USB wired mode. The official upstream `NOTICE.txt` is redistributed alongside the binary. |
| **PipeWire (`libpipewire-0.3` / `spa-0.2` C ABI)** | MIT | `crates/vcam-vcam-pipewire` | Referenced upstream `libpipewire-0.3` / `spa-0.2` stream and SPA POD binary ABI definitions to implement a zero-compile-dep, runtime-loaded (`libloading`) user-space `Video/Source` virtual camera node (`FrameVCam`) on Linux without requiring root or kernel modules. |
| **Google Conscrypt (`org.conscrypt:conscrypt-android`, BoringSSL)** | Apache-2.0 | `android/app/build.gradle.kts`, `android/app/src/main/java/com/vcam/android/security/` | Embedded Google Conscrypt TLS 1.3 security provider (powered by BoringSSL) delivering uniform TLS 1.3 true mTLS, RFC 5705 Exporter Keying Material (`exportKeyingMaterial`), and assembly-accelerated `AES-128-GCM` / `ChaCha20-Poly1305` across Android API 24–36. |
| **Linux Packaging Tooling (`nFPM`, `AppImage/type2-runtime`, `io.qt.PySide.BaseApp`)** | MIT / LGPL-3.0 | `packaging/linux/`, `packaging/flatpak/`, `.github/workflows/release.yml` | Used during CI/release packaging to assemble `.deb`, `.rpm`, FUSE3-compatible `.AppImage`, and Flatpak bundles; `udev` USB vendor rules in `packaging/linux/51-framevcam-android.rules` use standard systemd `uaccess` tags. |

---

## 2. Core Third-Party Dependencies

### Rust Workspace (`crates/`)
- `pyo3`, `numpy` — MIT / Apache-2.0
- `fast_image_resize` — MIT / Apache-2.0
- `yuvutils-rs` — BSD-3-Clause / Apache-2.0
- `reed-solomon-simd` — MIT
- `rayon` — MIT / Apache-2.0
- `crossbeam-channel` — MIT / Apache-2.0
- `libloading` — ISC
- `thiserror` — MIT / Apache-2.0
- `rustls`, `rustls-pki-types`, `rcgen`, `x509-parser` *(VCAM v2 TLS 1.3 mTLS)* — Apache-2.0 / MIT / ISC
- `ring` *(TLS 1.3 crypto backend)* — ISC / OpenSSL / MIT (BoringSSL-derived)
- `aes-gcm`, `chacha20poly1305`, `p256`, `sha2`, `hmac`, `hkdf`, `rand`, `zeroize`, `base64` *(VU2 AEAD & RFC 9382 SPAKE2-P256)* — Apache-2.0 / MIT
- `criterion` *(dev-only)* — MIT / Apache-2.0

### Desktop (`desktop/`)
- `PySide6` (Qt 6) — LGPL-3.0 / GPL-3.0
- `PyAV` (`av` + FFmpeg) — BSD-3-Clause (PyAV); LGPL-2.1+ / GPL-2.0+ (FFmpeg, depending on wheel build flags)
- `pyvirtualcam` — GPL-2.0-or-later
- `NumPy` — BSD-3-Clause
- `Pillow` — HPND
- `qrcode` — BSD-3-Clause
- `PyInstaller` *(packaging/build-only)* — GPL-2.0-or-later with Bootloader Exception
- `maturin` *(build-only)* — MIT / Apache-2.0
- `pytest` *(dev-only)* — MIT

### Android (`android/`)
- `androidx.core:core-ktx`, `androidx.appcompat:appcompat`, `androidx.constraintlayout:constraintlayout` — Apache-2.0
- `com.google.android.material:material` — Apache-2.0
- `com.google.zxing:core`, `com.journeyapps:zxing-android-embedded` — Apache-2.0
- `org.conscrypt:conscrypt-android`, `org.conscrypt:conscrypt-openjdk-uber` *(test-only)* — Apache-2.0
- `junit:junit` *(test-only)* — EPL-1.0

---

## 3. License Compatibility

All dependencies and upstream references listed above are compatible with distribution under **GNU GPL v3.0** (`GPL-2.0-or-later`, `LGPL-2.1+`, `LGPL-3.0`, `Apache-2.0`, `MIT`, `BSD`, `ISC`, `HPND`).

If you believe any attribution or license notice is missing or inaccurate, please open an issue in this repository and we will promptly update it.
