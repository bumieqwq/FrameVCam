<h1 align="center">FrameVCam</h1>

<div align="center">
  <img src="assets/logo.png" width="128" height="128" alt="FrameVCam Logo" />
  <p>
    English | <a href="README.md">简体中文</a>
  </p>
  <p>
    Open-source, no-watermark Android virtual webcam and low-latency OBS capture suite with up to 4K60 / 1080p120, live ROI cropping, and standalone virtual camera drivers — a free DroidCam / Iriun alternative.
  </p>
  <p>
    <a href="https://github.com/bumieqwq/FrameVCam/actions/workflows/ci.yml"><img src="https://github.com/bumieqwq/FrameVCam/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
    <a href="https://github.com/bumieqwq/FrameVCam/releases"><img src="https://img.shields.io/github/v/release/bumieqwq/FrameVCam" alt="Release" /></a>
    <a href="https://github.com/bumieqwq/FrameVCam/wiki"><img src="https://img.shields.io/badge/Docs-Wiki-2f81f7" alt="Wiki" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPLv3-blue.svg" alt="License: GPL v3" /></a>
  </p>
</div>

## Supported Platforms

- **Android**: Android 7.0 and newer
- **Windows**: Windows 10 / 11 x64 with bundled 64/32-bit universal driver and Windows 11 native MF driver
- **Linux**: Major x64 distributions with rootless PipeWire virtual camera and `v4l2loopback` fallback
- **macOS**: macOS 12.7+ Intel x86_64 via OBS Virtual Camera output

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

- **Cross-Platform Standalone Virtual Cameras**
  - **Windows Dual Drivers**: Universal **FrameVCam** works across Chrome, Edge, Firefox, Zoom, Discord, WeChat, QQ, OBS, and 32-bit apps; **FrameVCam (MF)** supports Windows 11 Camera UWP and modern Teams up to 4K60 and portrait output with color-bar standby on disconnect.
  - **Rootless Linux Output**: Built-in PipeWire `Video/Source` virtual camera works directly with Firefox, Chrome, and OBS 30+ without kernel modules, alongside `v4l2loopback` support.
- **Multi-Channel OBS Studio Integration**
  - **Native OBS Plugin**: Built in Rust for millisecond-level latency, zero extra GPU encoding load, and instant clear on disconnect with an interactive installer.
  - **Local HTTP Streams & Clean Feed**: Plugin-free local port `19100` server for OBS Media or Browser Source, plus an opt-in borderless Clean Feed window.
- **Live Cropping, Theater Mode & Bilingual UI**
  - Drag to crop in real time, switch between match-input and match-output modes, rotate in 90° steps, mirror virtual camera output independently, customize resolution and FPS, toggle Theater Mode with `F`, and hot-switch Chinese/English live.
- **High-Performance Rust Core & Multi-Codec Support**
  - Supports **H.264, HEVC, and AV1** with live hot-switching and automatic fallback across **Rust HW, Rust SW, and Compatibility** decode modes.
- **Wi-Fi QR, USB Wired & Encrypted Transport**
  - Enabled by default with TLS 1.3 mutual authentication and hardware-adaptive media encryption, supporting QR scan, 6-digit code, and desktop click-to-approve pairing with automatic desktop-to-phone encryption sync. Built-in packet-loss recovery and one-click USB wired setup work seamlessly alongside IPv4/IPv6 and third-party virtual LAN tools.
- **Fullscreen Immersive Android Camera App**
  - Edge-to-edge viewfinder with collapsible clean HUD, compact 2-tab panel, orientation-following soft keyboard in landscape, multi-lens switching, continuous arc zoom dial, high-zoom minimap, torch, rotation lock, and up to 40 Mbps bitrate control.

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

## Quick Start

1. Download the desktop package and Android `APK` from [Releases](https://github.com/bumieqwq/FrameVCam/releases).
2. Install and open **FrameVCam** on your phone. On Windows, extract and run `VCamDesktop.exe`; on macOS, open the `.dmg` and drag `VCamDesktop.app` into Applications.
   > On macOS, if Gatekeeper reports an unverified developer or damaged app on first launch, run `xattr -cr /Applications/VCamDesktop.app` once in Terminal.
3. **Connect**:
   - **Wireless**: Ensure both devices share a LAN → click **QR** on desktop → scan from phone, or pair via 6-digit code or desktop click-to-approve.
   - **USB Wired**: Enable USB debugging on your phone → plug in cable → click **USB** on desktop → scan QR or connect to `127.0.0.1:9000` and tap Play.
4. Click **Start Virtual Camera** and select **FrameVCam**. For direct OBS integration, click **Install Plugin** and enable **SHM Direct**.

## Compatibility Notice

Because FrameVCam is maintained independently with a limited set of test devices, behavior may vary across setups:

- **Android OEM Differences**: High-FPS modes, physical multi-camera discovery, and HEVC / AV1 hardware encoding vary across vendors and Android versions.
- **GPU & Driver Differences**: AMD/Intel GPUs or older drivers may behave differently from NVIDIA hardware decoding. Switch to **Rust SW** or **Compatibility** mode in Desktop if decoding issues occur.
- **Windows Security Policies**: Smart App Control on Windows 11 may block unsigned native virtual camera drivers; use the universal **FrameVCam** driver in that case.

## Security & Network Disclaimer

- **As-Is Open Source & Encryption Scope**: FrameVCam is an independently maintained open-source project provided AS IS under GPL-3.0 without warranties of any kind. Built-in encryption and pairing protect everyday transfers and access control, but have not undergone formal third-party security audits; please evaluate suitability for your own use case.
- **Public Exposure & Cross-Network Risks**: FrameVCam is designed for LAN and local USB use and includes no built-in NAT traversal or relay service. If you expose its listening port to the public internet or connect across external networks via third-party tunneling or port-forwarding tools, you assume full responsibility for port scans, unauthorized access, data exposure, and related network risks.
- **Temporary Plaintext Mode**: Manually enabling loopback plaintext or disabling global encryption is intended solely for trusted local troubleshooting; traffic is unencrypted until encryption automatically restores on restart.
- **Lawful Use**: Please comply with applicable local laws and respect personal privacy when capturing or streaming video.

## Documentation & Wiki

- [Wiki Home](https://github.com/bumieqwq/FrameVCam/wiki)
- [Features Guide](https://github.com/bumieqwq/FrameVCam/wiki/Features-Guide)
- [Virtual Camera & OBS Integration](https://github.com/bumieqwq/FrameVCam/wiki/Virtual-Camera-and-OBS)
- [Architecture Overview](https://github.com/bumieqwq/FrameVCam/wiki/Architecture)
- [FAQ & Troubleshooting](https://github.com/bumieqwq/FrameVCam/wiki/FAQ-and-Troubleshooting)

## Verify Release Artifacts

```bash
gh attestation verify vcam-desktop-windows-x64-v0.14.1.zip --repo bumieqwq/FrameVCam
```

## Build from Source

```bash
# Rust unit tests
cargo test -p vcam-proto --features security
cargo test -p vcam-proto -p vcam-media-native -p vcam-obs-plugin -p vcam-vcam-pipewire -p vcam-vcam-dshow

# Desktop (Windows: Python 3.12 / macOS 12.7 Intel: Python 3.11 / Linux: Python 3.11-3.14)
cd desktop
pip install -r requirements-win.txt -e .   # macOS: requirements-mac12.txt; Linux: requirements-linux.txt
python -m vcam_desktop

# Linux source build & install
make -f packaging/linux/Makefile build
make -f packaging/linux/Makefile test
sudo make -f packaging/linux/Makefile install PREFIX=/usr/local

# Android (JDK 17 + Android SDK)
cd android
./gradlew assembleDebug
```

## License

Licensed under the [GNU General Public License v3.0 (GPL-3.0)](LICENSE). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for upstream attributions, modifications, and third-party dependencies.
