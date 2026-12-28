# FrameVCam

English | [简体中文](README.md)

An open-source, no-watermark Android virtual webcam for **Windows 10/11**, **macOS 12.7+ Intel**, and **major Linux distributions** — a free DroidCam / Iriun alternative with **USB & Wi-Fi**, **up to 4K60 / 1080p120**, **live ROI cropping**, **standalone Windows drivers & rootless Linux PipeWire virtual camera**, and a **low-latency Rust OBS Studio plugin**.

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

- **Dual Standalone Windows Virtual Camera Drivers**
  - **FrameVCam**: Universal 64-bit & 32-bit virtual camera supporting up to 4K60 and portrait output across Chrome, Edge, Firefox, Zoom, Discord, WeChat, QQ, OBS, and legacy 32-bit apps.
  - **FrameVCam (MF)**: Windows 11 native virtual camera compatible with Windows 11 Camera UWP and modern Teams.
  - Both drivers can be installed independently or coexist seamlessly. Frames travel purely in memory with zero disk writes, and a TV color-bar standby card appears automatically when disconnected.
- **Multi-Channel OBS Studio Integration**
  - **Native OBS Plugin**: Built in Rust for millisecond-level latency, zero extra GPU encoding overhead, and instant clear on disconnect, complete with an interactive OBS directory verification installer.
  - **Plugin-Free Local HTTP Streams**: Built-in local port `19100` server for OBS Media Source or Browser Source, supporting raw pass-through and cropped streams.
  - **Opt-In Clean Feed Window**: Default off; enable on demand for window capture or secondary monitoring.
- **Live Cropping, Theater Mode & Bilingual UI**
  - Drag to crop in real time, switch between match-input and match-output crop modes, rotate in 90° steps, mirror virtual camera output horizontally, customize output resolution and FPS, toggle Theater Mode (`F`), and hot-switch Chinese/English live.
- **High-Performance Rust Core & Multi-Codec Support**
  - Supports **H.264, HEVC, and AV1** with live hot-switching and automatic fallback across **Rust HW, Rust SW, and Compatibility** decode modes.
- **TLS 1.3 mTLS Security, 3 Pairing Flows & Tunnel-Ready Connectivity**
  - Encrypted by default with **TLS 1.3 true mTLS** (Rust `rustls` on Desktop + **Google Conscrypt** on Android 7.0–16) and hardware-adaptive **VU2 AEAD UDP encryption** (`AES-128-GCM` HW preferred, automatic `ChaCha20-Poly1305` fallback for legacy devices). Supports **QR direct pin**, **6-digit SPAKE2 connect code** (inactive by default, 5-min TTL, permanently invalidates after 5 failures without IP banning), and **Desktop click-to-approve** with 6-digit SAS verification.
  - Dual-stack IPv4/IPv6 listener ready for Tailscale, ZeroTier, WireGuard, FRP, or public IP links with Windows Firewall tunnel diagnostics; session-only loopback & global plaintext toggles require warning confirmation and auto-restore encryption on restart; bundled USB tooling supports multi-device selection and auto-reconnect.
- **Fullscreen Immersive Android Camera App**
  - Edge-to-edge fullscreen viewfinder with collapsed system bars and collapsible clean HUD, compact 2-tab settings panel, orientation-following soft keyboard in landscape, multi-lens switching, continuous arc zoom dial, high-zoom minimap, torch, rotation lock, and live bitrate control up to 40 Mbps.
- **Open Source & Verifiable**
  - Licensed under GPL-3.0 with no watermarks or subscriptions. Releases are built from source by GitHub Actions with checksums and SLSA provenance attestations.

## Output Guide

| Use Case | Recommended Option | Highlights |
| --- | --- | --- |
| **Lowest-latency OBS capture** | **Native OBS Plugin** | 1–3 ms latency, zero extra GPU encode load, instant clear |
| **Browsers, meeting apps & 32-bit apps** | **FrameVCam Driver** | Broadest compatibility, 4K60 & portrait support |
| **Windows 11 Camera UWP / modern Teams** | **FrameVCam (MF) Driver** | Native Windows 11 support, pure-RAM zero disk wear, color-bar standby |
| **Plugin-free OBS capture** | **Local HTTP Stream** | `/raw.ts` pass-through and `/cropped.mjpg` or `/cropped.ts` cropped streams |

## Performance Reference

| Channel / Metric | 1080p60 | 1080p120 | 4K60 |
| --- | ---: | ---: | ---: |
| **Native OBS Plugin** | **1.02 ms** | **0.95 ms** | **2.24 ms** |
| **Standalone Virtual Camera** | **1.41 ms** | **1.37 ms** | **3.31 ms** |
| **OBS Local Stream** (HW encode) | 38.2 ms | 21.0 ms | 48.3 ms |
| **OBS Local Stream** (SW fallback) | 38.3 ms | — | 47.5 ms |
| **Decode & Transform CPU (single-core eq.)** | ~10.7% | ~24–27% | ~10–12% |

- **Test Devices**: Windows 11 / AMD Ryzen 9 9955HX / RTX 5070 Ti Laptop GPU; Xiaomi 14 Pro & Android emulator.
- **Disclaimer**: Measurements reflect a single test setup and environment. Actual latency, frame rate, and resource usage vary with hardware, network/USB conditions, and output settings.

## Compatibility Notice

Because FrameVCam is maintained independently with a limited set of test devices (primarily Windows 11 + NVIDIA GPU, macOS 12.7+ Intel, and a small number of Android devices and emulators), behavior may vary across setups:

- **Android OEM Differences**: High-FPS modes, physical multi-camera discovery, and HEVC / AV1 hardware encoding vary across vendors and Android versions.
- **GPU & Driver Differences**: AMD/Intel GPUs or older drivers may behave differently from NVIDIA hardware decoding. If you encounter decoding issues, switch to **Rust SW** or **Compatibility** mode in Desktop.
- **Windows Security Policies**: Smart App Control on Windows 11 may block unsigned native virtual camera drivers; in that case, use the universal **FrameVCam** driver.
- **Feedback Welcome**: Please open an issue with your OS version, phone model, GPU model, and symptoms to help improve compatibility.

## Requirements

- **Phone**: Android 7.0 or newer.
- **Computer**: Windows 10/11 (x64), macOS 12.7+ (Intel x86_64), or major Linux distributions (x86_64).
- **Virtual Camera**:
  - **Windows**: Use the built-in one-click **FrameVCam** driver.
  - **Linux**: Built-in **PipeWire Native** virtual camera (zero root, Secure-Boot & Flatpak safe, works directly with Firefox, Chrome, and OBS 30+) plus **`v4l2loopback`** fallback for legacy V4L2-only apps.
  - **macOS**: Install **OBS Studio** and toggle its Virtual Camera once to initialize the system extension.

## Quick Start

1. Download the desktop package and Android `APK` from [Releases](https://github.com/bumieqwq/FrameVCam/releases).
2. Install and open **FrameVCam** on your phone. On Windows, extract and run `VCamDesktop.exe`; on macOS, open the `.dmg` and drag `VCamDesktop.app` into Applications.
   > On macOS, if Gatekeeper reports an unverified developer or damaged app on first launch, run `xattr -cr /Applications/VCamDesktop.app` once in Terminal.
3. **Connect**:
   - **Wireless**: Ensure both devices share a LAN → click **QR Pair** on desktop → scan from phone.
   - **USB Wired**: Enable USB debugging on your phone → plug in cable → click **USB Wired** on desktop → connect to `127.0.0.1:9000` on phone and tap Play.
4. Click **Start Virtual Camera** and select **FrameVCam**. For direct OBS integration, click **Install OBS Plugin** and enable **Direct Plugin**.

## Documentation & Wiki

- [Wiki Home](https://github.com/bumieqwq/FrameVCam/wiki)
- [Features Guide](https://github.com/bumieqwq/FrameVCam/wiki/Features-Guide)
- [Virtual Camera & OBS Integration](https://github.com/bumieqwq/FrameVCam/wiki/Virtual-Camera-and-OBS)
- [Architecture Overview](https://github.com/bumieqwq/FrameVCam/wiki/Architecture)
- [FAQ & Troubleshooting](https://github.com/bumieqwq/FrameVCam/wiki/FAQ-and-Troubleshooting)

## Verify Release Artifacts

```bash
gh attestation verify vcam-desktop-windows-x64-v0.14.0.zip --repo bumieqwq/FrameVCam
```

## Build from Source

```bash
# Rust unit tests
cargo test -p vcam-proto -p vcam-media-native -p vcam-obs-plugin -p vcam-vcam-pipewire -p vcam-vcam-dshow

# Desktop (Windows: Python 3.12 / macOS 12.7 Intel: Python 3.11 / Linux: Python 3.11-3.14)
cd desktop
pip install -r requirements-win.txt -e .   # macOS: requirements-mac12.txt; Linux: requirements-linux.txt
python -m vcam_desktop

# Linux source build & install (see also packaging/linux/arch/PKGBUILD & packaging/flatpak/)
make -f packaging/linux/Makefile build
make -f packaging/linux/Makefile test
sudo make -f packaging/linux/Makefile install PREFIX=/usr/local

# Android (JDK 17 + Android SDK)
cd android
./gradlew assembleDebug
```

## License

Licensed under the [GNU General Public License v3.0 (GPL-3.0)](LICENSE). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for upstream attributions, modifications, and third-party dependencies.
