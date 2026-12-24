# Third-Party Notices & Open-Source Attribution

VCam is licensed under the **GNU General Public License v3.0 (`GPL-3.0-or-later`)**; see [LICENSE](LICENSE) for the full license text.

This document lists upstream open-source projects whose interfaces, architecture, or assets are referenced, adapted, or redistributed in VCam, along with modifications made by VCam contributors and core runtime dependencies.

---

## 1. Referenced / Adapted Open-Source Projects & Modifications

| Upstream Project | License | VCam Location | Notes & Modifications |
| :--- | :--- | :--- | :--- |
| **OBS Studio** (`libobs` C ABI) | GPL-2.0-or-later | `crates/vcam-obs-plugin` | Referenced `libobs` plugin C ABI definitions and video frame conventions to implement a zero-Qt, pure-Rust dynamic library that resolves symbols from the host OBS process (OBS 28–32+), reads VCam's lock-free 3-slot shared-memory NV12 queue, and outputs `NULL` frames on disconnect to clear the view. |
| **OBS Studio** (`win-dshow/virtualcam-module`) | GPL-2.0-or-later | `crates/vcam-vcam-dshow` | Modeled on the DirectShow virtual camera COM source filter architecture and registration model; reimplemented in pure Rust as an independent filter (`"VCam Virtual Camera"`) with a unique CLSID (`{7C4E9B21-6F3A-4D88-B9E2-5A1D3F8E4C01}`) to avoid conflicts with `OBS Virtual Camera`, adding native `NV12` / `YUY2` / `RGB24` support up to 4K60 & portrait `1080×1920` and a standby frame on disconnect. |
| **Google Material Symbols** (via Iconify) | Apache-2.0 | `assets/icons/manifest.json`, `desktop/`, `android/` | Synced as SVG via `scripts/sync_icons.py` and converted to Android `VectorDrawable` resources; colors and stroke sizing are adapted for VCam's dark UI themes. |
| **Android SDK Platform-Tools (`adb`)** | Apache-2.0 | Release bundle `vendor/adb/` | Fetched and SHA256-verified from official Google repositories via `scripts/fetch_adb.py` and minimally bundled for one-click USB wired mode. The official upstream `NOTICE.txt` is redistributed alongside the binary. |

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
- `criterion` *(dev-only)* — MIT / Apache-2.0

### Desktop (`desktop/`)
- `PySide6` (Qt 6) — LGPL-3.0 / GPL-3.0
- `PyAV` (`av` + FFmpeg) — BSD-3-Clause (PyAV); LGPL-2.1+ / GPL-2.0+ (FFmpeg, depending on wheel build flags)
- `pyvirtualcam` — GPL-2.0-or-later
- `NumPy` — BSD-3-Clause
- `Pillow` — HPND
- `qrcode` — BSD-3-Clause
- `pytest` *(dev-only)* — MIT

### Android (`android/`)
- `androidx.core:core-ktx`, `androidx.appcompat:appcompat`, `androidx.constraintlayout:constraintlayout` — Apache-2.0
- `com.google.android.material:material` — Apache-2.0
- `com.google.zxing:core`, `com.journeyapps:zxing-android-embedded` — Apache-2.0
- `junit:junit` *(test-only)* — EPL-1.0

---

## 3. License Compatibility

All dependencies and upstream references listed above are compatible with distribution under **GNU GPL v3.0** (`GPL-2.0-or-later`, `LGPL-2.1+`, `LGPL-3.0`, `Apache-2.0`, `MIT`, `BSD`, `ISC`, `HPND`).

If you believe any attribution or license notice is missing or inaccurate, please open an issue in this repository and we will promptly update it.
