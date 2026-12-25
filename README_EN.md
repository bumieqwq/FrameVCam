# FrameVCam

English | [简体中文](README.md)

An open-source, no-watermark Android virtual webcam for **Windows 10/11 (x64)** and **macOS 12.7+ (Intel x86_64)** — a free DroidCam / Iriun alternative featuring **USB / Wi-Fi**, **up to 4K60 / 1080p120**, **live ROI cropping**, **dual standalone Windows virtual camera drivers** (64+32-bit DirectShow + pure-RAM Windows 11 Media Foundation), and a **low-latency Rust OBS Studio plugin**.

> `FrameVCam` is the project display brand and virtual camera device name. For maximum upgrade and tooling compatibility, underlying binaries and identifiers remain `VCamDesktop.exe` / `VCamDesktop.app` / `vcam_obs.dll` / `vcam_virtualcam64.dll` / `vcam_virtualcam32.dll` / `vcam_mf_source64.dll` / `com.vcam.android`.

[![CI](https://github.com/bumieqwq/FrameVCam/actions/workflows/ci.yml/badge.svg)](https://github.com/bumieqwq/FrameVCam/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/bumieqwq/FrameVCam)](https://github.com/bumieqwq/FrameVCam/releases)
[![Wiki](https://img.shields.io/badge/Docs-Wiki-2f81f7)](https://github.com/bumieqwq/FrameVCam/wiki)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)

## Preview

<table>
  <tr>
    <td width="72%" valign="top">
      <img src="assets/screenshots/desktop.png" alt="FrameVCam Desktop" />
    </td>
    <td width="28%" valign="top">
      <img src="assets/screenshots/android.png" alt="FrameVCam Android" />
    </td>
  </tr>
</table>

## Features

- **Dual Standalone Windows Virtual Camera Drivers (Independent or Coexisting)**
  - **`FrameVCam` (Classic 64+32-bit DirectShow)**: Installs and registers both `vcam_virtualcam64.dll` and WOW64 `vcam_virtualcam32.dll` in a single UAC prompt, supporting `NV12 / YUY2 / I420 / RGB24 / RGB32`, up to 4K60, and portrait `1080×1920` across Chrome / Edge / Firefox, Zoom, Discord, WeChat, QQ, OBS, and legacy 32-bit clients.
  - **`FrameVCam (MF)` (Windows 11 Native Media Foundation)**: Persistent L2 System virtual camera compatible with Windows 11 Camera UWP, Settings preview, and modern MSIX Teams. Uses **100% pure-RAM cross-session shared memory (`Global\VCamMfShmV1`, 0 bytes SSD write wear)** and displays a broadcast **SMPTE TV "NO SIGNAL" color-bar standby card** on disconnect (shared visually with DirectShow).
  - **Seamless Coexistence**: In `auto` mode, Desktop feeds both drivers simultaneously with zero runtime admin privileges (plus a one-click short-lived UAC fallback helper if needed).
- **Multi-Channel OBS Studio Integration**
  - **Native Rust OBS Plugin (`vcam_obs.dll` / `libvcam_obs.dylib`)**: Zero Qt dependencies, reads lock-free triple-buffered shared memory directly (~1–3 ms latency, zero extra GPU encoding overhead, `<1 ms` clear on disconnect), with an interactive OBS directory verification & UAC installer dialog.
  - **Plugin-Free Local HTTP Streams**: Built-in `127.0.0.1:19100` server providing `/raw.ts` (zero-reencode pass-through), `/cropped.ts` (NVENC / `libx264` MPEG-TS), `/cropped.mjpg`, and `/view` (auto-reconnecting browser source).
  - **Opt-In Clean Feed Window**: Default OFF, never auto-pops.
- **Live ROI Cropping & Transform**
  - Draggable crop canvas with distinct **`match_input`** (auto-sync output res/FPS) and **`match_output`** (maximal inscribed crop) modes, 90° rotation, **virtual-camera-only horizontal mirror toggle**, and custom output resolution/FPS.
- **High-Performance Rust Core & Multi-Codec Decoding**
  - Powered by Rust `vcam_core` (SIMD crop/rotate/YUV, Reed-Solomon FEC, MPEG-TS muxer, lock-free shared memory), supporting **H.264 / HEVC / AV1** hardware decoding and **NVIDIA NVDEC silicon crop+resize**.
  - Automatic 3-tier fallback & live hot-switching: **`rust_native` (Rust HW) → `rust_sw` (Rust SW) → `compat_pyav` (PyAV Compat)**.
- **Wireless QR & USB Wired Plug-and-Play**
  - **Wi-Fi**: Offline QR pairing with hybrid TCP control + UDP media & RS-FEC packet-loss recovery.
  - **USB Wired**: Bundled official SHA256-verified `adb` with auto-reconnection and multi-device selection.
- **Cinema-Style Android Camera App**
  - Camera2 + MediaCodec with lens switching, logarithmic arc zoom dial, high-zoom minimap, torch, rotation lock, high-FPS (60/120fps) capability probing, and live bitrate control (up to 40 Mbps).
- **Open Source & Verifiable**
  - GPL-3.0 licensed, no watermarks or subscriptions. Releases are built from source by GitHub Actions with `SHA256SUMS.txt`, SLSA provenance attestations, `LICENSE`, and `THIRD_PARTY_NOTICES.md`.

## Output Channel Guide

| Use Case | Recommended Channel | Characteristics |
| --- | --- | --- |
| **Lowest-latency OBS capture** | **Native OBS Plugin (`vcam_obs.dll`)** | **~0.95–2.24 ms** · `0% NVENC` · instant clear |
| **Browsers / Meeting apps / 32-bit apps** | **`FrameVCam` (DirectShow 64+32-bit)** | **~1.41–3.31 ms** · 4K60 & portrait · zero conflicts |
| **Windows 11 Camera UWP / modern Teams** | **`FrameVCam (MF)` (Win11 MF Driver)** | Pure-RAM 0-byte SSD wear · System persistent · SMPTE card |
| **No-plugin OBS Media Source (no crop)** | **HTTP `/raw.ts`** (`0 MB` network buffer) | Zero-reencode pass-through (H.264 / HEVC) |
| **No-plugin OBS Media/Browser Source (cropped)** | **`/cropped.mjpg` (<=1080p60) or `/cropped.ts`** | Singleflight cache & `libx264` software fallback |

## Performance & Stability Reference

| Channel / Metric | 1080p60 | 1080p120 | 4K60 |
| --- | ---: | ---: | ---: |
| **Native OBS Plugin** (`vcam_obs.dll`) | **1.02 ms** | **0.95 ms** | **2.24 ms** |
| **Standalone Virtual Camera** (`FrameVCam`) | **1.41 ms** | **1.37 ms** | **3.31 ms** |
| **OBS Local Stream** (`/cropped.ts` NVENC) | 38.2 ms | 21.0 ms | 48.3 ms |
| **Software Fallback** (`/cropped.ts` `libx264`) | 38.3 ms | — | 47.5 ms |
| **Decode & Transform CPU (single-core eq.)** | ~10.7% | ~24–27% | ~10–12% |

- **Test Devices**: Windows 11 / AMD Ryzen 9 9955HX / RTX 5070 Ti Laptop GPU; Android phone (Xiaomi 14 Pro) & Android emulator.
- **Safety Verification (`v0.11.2`)**: C++ MF 200-cycle lifecycle + 4-thread concurrency storm passed with `DllCanUnloadNow == S_OK` (handle delta `0`, private memory delta `0.00 MiB`); kernel `GetProcessIoCounters` verified **0 bytes written to disk** across `20.86 GiB` of 4K pure-RAM dual-driver traffic; 60s 1080p120 & 20s 4K60 4-channel soaks ran with near-zero memory/handle drift.
- **Disclaimer**: Measurements reflect a single test setup and environment. Actual latency, frame rate, and resource usage vary with hardware, network/USB conditions, driver versions, and output settings.

## Compatibility Notice

Because FrameVCam is maintained independently with a **limited set of test devices** (primarily Windows 11 x64 + NVIDIA GPU, macOS 12.7+ Intel, and a small number of Android devices/emulators), compatibility may vary across hardware and OS configurations:

- **Android OEM Differences**: Camera2 high-FPS modes (60/120fps), physical multi-camera discovery, and HEVC/AV1 hardware encoding vary across vendors and Android versions.
- **GPU & Driver Differences**: AMD/Intel GPUs or older drivers may behave differently from NVIDIA NVDEC. If you encounter decoding issues or artifacts, switch to **`rust_sw` (software)** or **`compat_pyav` (compatibility mode)** in Desktop.
- **Windows Security Policies**: Smart App Control or enterprise WDAC policies on Windows 11 may block unsigned native MF drivers (`0x80070005`); in that case, use the classic DirectShow **`FrameVCam`** driver.
- **Feedback Welcome**: Please open an issue with your OS version, phone model/Android version, GPU model, and symptoms to help improve compatibility.

## Requirements

- **Phone**: Android 7.0 or newer.
- **Computer**: Windows 10/11 (x64) or macOS 12.7+ (Intel x86_64).
- **Virtual Camera**:
  - **Windows**: Built-in one-click **FrameVCam** (64+32-bit DirectShow) and optional **FrameVCam (MF)** (Windows 11) recommended; also compatible with OBS Virtual Camera and UnityCapture.
  - **macOS**: Install **OBS Studio** and toggle its Virtual Camera once to initialize the system extension.

## Quick Start

1. Download the desktop package and Android `APK` from [Releases](https://github.com/bumieqwq/FrameVCam/releases).
2. Install and open **FrameVCam** on your phone. On Windows, extract and run `VCamDesktop.exe`; on macOS, open the `.dmg` and drag `VCamDesktop.app` into Applications.
   > On macOS, if Gatekeeper reports an unverified developer or damaged app on first launch, run `xattr -cr /Applications/VCamDesktop.app` once in Terminal.
3. **Connect**:
   - **Wireless**: Ensure both devices share a LAN → click QR Pair on desktop → scan from phone.
   - **USB Wired**: Enable USB debugging on your phone → plug in cable → click USB Wired on desktop → enter `127.0.0.1:9000` on phone and tap Play.
4. Click **Start Virtual Camera** and select **FrameVCam** in your browser/meeting/streaming app (or **FrameVCam (MF)** for Windows 11 Camera UWP). For direct OBS integration, click **Install OBS Plugin** to confirm your OBS directory and enable **Direct Plugin**.

## Documentation & Wiki

- [Wiki Home](https://github.com/bumieqwq/FrameVCam/wiki)
- [Features Guide](https://github.com/bumieqwq/FrameVCam/wiki/Features-Guide)
- [Virtual Camera & OBS Integration](https://github.com/bumieqwq/FrameVCam/wiki/Virtual-Camera-and-OBS)
- [Architecture Overview](https://github.com/bumieqwq/FrameVCam/wiki/Architecture)
- [FAQ & Troubleshooting](https://github.com/bumieqwq/FrameVCam/wiki/FAQ-and-Troubleshooting)

## Verify Release Artifacts

```bash
gh attestation verify vcam-desktop-windows-x64-v0.11.2.zip --repo bumieqwq/FrameVCam
```

## Build from Source

```bash
# Rust tests & native drivers/plugins
cargo test -p vcam-proto -p vcam-media-native -p vcam-obs-plugin -p vcam-vcam-dshow

# Desktop (Windows: Python 3.12 / macOS 12.7 Intel: Python 3.11)
cd desktop
pip install -r requirements-win.txt -e .   # Use requirements-mac12.txt on macOS
python -m vcam_desktop

# Android (JDK 17 + Android SDK)
cd android
./gradlew assembleDebug
```

## License

Licensed under the [GNU General Public License v3.0 (GPL-3.0)](LICENSE). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for upstream attributions, modifications, and third-party dependencies.
