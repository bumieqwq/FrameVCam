# FrameVCam

English | [简体中文](README.md)

An open-source, no-watermark Android virtual webcam for Windows & macOS — a free DroidCam / Iriun alternative with live cropping, 4K60 / 1080p120, a standalone DirectShow driver and a low-latency Rust OBS Studio plugin. Over USB or Wi-Fi.

> `FrameVCam` is the project display brand and virtual camera device name. For maximum upgrade and tooling compatibility, underlying binaries and identifiers remain `VCamDesktop.exe` / `VCamDesktop.app` / `vcam_obs.dll` / `vcam_virtualcam64.dll` / `vcam_virtualcam32.dll` / `com.vcam.android`.

[![CI](https://github.com/bumieqwq/FrameVCam/actions/workflows/ci.yml/badge.svg)](https://github.com/bumieqwq/FrameVCam/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/bumieqwq/FrameVCam)](https://github.com/bumieqwq/FrameVCam/releases)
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

## Highlights

- **Open Source & Free**: Licensed under GPL-3.0 with no watermarks or subscriptions. Releases are built from source by GitHub Actions with SHA256 checksums and SLSA provenance attestations.
- **Native OBS Studio Plugin**: Lightweight pure-Rust plugin reading lock-free shared-memory NV12 frames directly (~1–3 ms latency, zero extra GPU encoding overhead, instant clear on disconnect) with an interactive OBS path verification & UAC installer dialog.
- **Standalone Windows Virtual Camera Drivers (`FrameVCam` & `FrameVCam (MF)`)**: Built-in **64+32-bit DirectShow** (`FrameVCam`) plus optional **Windows 11 Native Media Foundation System driver** (`FrameVCam (MF)`) supporting `NV12 / YUY2 / I420 / RGB24 / RGB32`, up to 4K60 and portrait output — compatible with Windows 11 Camera UWP, modern MSIX Teams, Chrome / Edge / Firefox, Zoom, Discord, WeChat, QQ, legacy 32-bit apps, and OBS without requiring OBS Virtual Camera.
- **Wireless & USB Plug-and-Play**: One-tap QR pairing over LAN or USB wired mode with bundled official `adb`, adaptive fallback, and packet-loss recovery.
- **Live Cropping & Multi-Codec Acceleration**: Draggable ROI crop canvas, output horizontal mirror toggle, H.264 / HEVC / AV1 hardware decoding, and a high-performance Rust core.

## Performance Reference

| Channel / Metric | 1080p60 | 1080p120 | 4K60 |
| --- | ---: | ---: | ---: |
| **Native OBS Plugin** (`vcam_obs.dll`) | **1.02 ms** | **0.95 ms** | **2.24 ms** |
| **Standalone Virtual Camera** (`FrameVCam`) | **1.41 ms** | **1.37 ms** | **3.31 ms** |
| **OBS Local Stream** (`/cropped.ts` NVENC) | 38.2 ms | 21.0 ms | 48.3 ms |
| **Software Fallback** (`/cropped.ts` `libx264`) | 38.3 ms | — | 47.5 ms |
| **Decode & Transform CPU (single-core eq.)** | ~10.7% | ~24–27% | ~10–12% |

- **Test Devices**:
  - PC: Windows 11 / AMD Ryzen 9 9955HX / RTX 5070 Ti Laptop GPU
  - Phone: Android Phone
- **Disclaimer**: Measurements above reflect a single test setup and environment. Actual latency, frame rate, and resource usage vary with hardware, network/USB conditions, driver versions, and output settings.

## Requirements

- **Phone**: Android 7.0 or newer.
- **Computer**: Windows 10/11 (x64) or macOS 12.7+ (Intel x86_64).
- **Virtual Camera**:
  - **Windows**: Built-in one-click **FrameVCam** standalone driver recommended; also compatible with OBS Virtual Camera and UnityCapture.
  - **macOS**: Install **OBS Studio** and toggle its Virtual Camera once to initialize the system extension.

## Quick Start

1. Download the desktop package and Android `APK` from [Releases](https://github.com/bumieqwq/FrameVCam/releases).
2. Install and open **FrameVCam** on your phone. On Windows, extract and run `VCamDesktop.exe`; on macOS, open the `.dmg` and drag `VCamDesktop.app` into Applications.
   > On macOS, if Gatekeeper reports an unverified developer or damaged app on first launch, run `xattr -cr /Applications/VCamDesktop.app` once in Terminal.
3. **Connect**:
   - **Wireless**: Ensure both devices share a LAN → click QR Pair on desktop → scan from phone.
   - **USB Wired**: Enable USB debugging on your phone → plug in cable → click USB Wired on desktop → enter `127.0.0.1:9000` on phone and tap Play.
4. Click **Start Virtual Camera** and select **FrameVCam** in your browser/meeting/streaming app. For direct OBS integration, click **Install OBS Plugin** to confirm your OBS directory and enable **Direct Plugin**.

## Verify Release Artifacts

```bash
gh attestation verify vcam-desktop-windows-x64-v0.11.0.zip --repo bumieqwq/FrameVCam
```

## Build from Source

```bash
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
