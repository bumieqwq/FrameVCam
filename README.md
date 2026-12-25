# FrameVCam

[English](README_EN.md) | 简体中文

开源免费无水印的安卓手机虚拟摄像头，支持 Windows / macOS、USB / Wi-Fi、4K60 / 1080p120、实时自由裁剪、独立 DirectShow 驱动、Rust 低延迟 OBS 原生插件，DroidCam / Iriun 开源替代。

> `FrameVCam` 为项目与虚拟摄像头设备展示名；为保持最大升级与脚本兼容性，可执行程序、安装包与底层组件沿用 `VCamDesktop.exe` / `VCamDesktop.app` / `vcam_obs.dll` / `vcam_virtualcam64.dll` / `vcam_virtualcam32.dll` / `com.vcam.android` 命名。

[![CI](https://github.com/bumieqwq/FrameVCam/actions/workflows/ci.yml/badge.svg)](https://github.com/bumieqwq/FrameVCam/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/bumieqwq/FrameVCam)](https://github.com/bumieqwq/FrameVCam/releases)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)

## 界面预览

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

## 核心优势

- **开源免费 · 无水印无订阅**：基于 GPL-3.0 协议完全开源，所有 Release 均由 GitHub Actions 从源码自动构建并附带校验与溯源证明。
- **OBS 原生插件直连**：轻量级纯 Rust 插件（`vcam_obs.dll` / `libvcam_obs.dylib`）直接读取共享内存画面，毫秒级延迟、零额外 GPU 编码占用、断流自动清画，内置智能路径确认与 UAC 安装向导。
- **独立虚拟摄像头驱动 (`FrameVCam` / `FrameVCam (MF)`)**：Windows 内置 **64+32 位经典 DirectShow**（`FrameVCam`）与 **Windows 11 原生 Media Foundation 常驻驱动**（`FrameVCam (MF)`），原生支持 `NV12 / YUY2 / I420 / RGB24 / RGB32`、4K60 与竖屏输出，全面兼容 Windows 11 自带相机 UWP、新版 Teams、Chrome / Edge / Firefox、微信、QQ、会议软件、OBS 与 32 位客户端，两者可独立安装或安全共存。
- **无线 & USB 即插即用**：支持局域网扫码一键连接与 USB 有线直连，内置官方 `adb`，弱网自动回落与抗丢包恢复。
- **实时裁剪与多编码硬解**：自由框选输出区域，支持跟随输入/跟随输出、仅虚拟摄像头水平镜像、H.264 / HEVC / AV1 硬解切换与高性能 Rust 内核。

## 性能参考

| 场景 / 通道 | 1080p60 | 1080p120 | 4K60 |
| --- | ---: | ---: | ---: |
| **OBS 原生插件** (`vcam_obs.dll`) | **1.02 ms** | **0.95 ms** | **2.24 ms** |
| **独立虚拟摄像头** (`FrameVCam`) | **1.41 ms** | **1.37 ms** | **3.31 ms** |
| **OBS 本地拉流** (`/cropped.ts` NVENC) | 38.2 ms | 21.0 ms | 48.3 ms |
| **纯软编回退** (`/cropped.ts` `libx264`) | 38.3 ms | — | 47.5 ms |
| **解码与变换单核 CPU 占用** | ~10.7% | ~24–27% | ~10–12% |

- **测试设备**：
  - 电脑端：Windows 11 / AMD Ryzen 9 9955HX / RTX 5070 Ti Laptop GPU
  - 手机端：Xiaomi 14 Pro
- **免责声明**：以上数据仅代表上述测试设备与当前环境下的单次实测结果，实际延迟、帧率与资源占用会因硬件配置、网络/USB 环境、驱动版本及输出设置而有所不同，仅供参考。

## 环境要求

- **手机端**：Android 7.0 及以上。
- **电脑端**：Windows 10/11 (x64) 或 macOS 12.7+ (Intel x86_64)。
- **虚拟摄像头**：
  - **Windows**：推荐使用桌面端一键注册的 **FrameVCam** 独立驱动，也兼容 OBS 虚拟摄像头与 UnityCapture。
  - **macOS**：安装 **OBS Studio** 并先在 OBS 内开关一次虚拟摄像机完成初始化。

## 快速开始

1. 前往 [Releases](https://github.com/bumieqwq/FrameVCam/releases) 下载对应系统的桌面端安装包与安卓 `APK`。
2. 手机安装并打开 **FrameVCam**；Windows 解压运行 `VCamDesktop.exe`，macOS 打开 `.dmg` 将 `VCamDesktop.app` 拖入「应用程序」。
   > macOS 首次打开如提示「无法验证开发者」或「已损坏」，在终端执行一次 `xattr -cr /Applications/VCamDesktop.app` 即可。
3. **连接方式**：
   - **无线**：同局域网下，电脑点「扫码连接」→ 手机扫码直连。
   - **USB 有线**：开启手机「USB 调试」并连接数据线 → 电脑点「USB 有线」→ 手机输入 `127.0.0.1:9000` 点击播放。
4. 点击 **「开启虚拟摄像头」** 并在会议/浏览器/OBS 中选择 **FrameVCam** 即可使用；如需 OBS 原生直连，点击 **「安装 OBS 插件」** 确认 OBS 位置并开启 **「插件直连」**。

## 校验构建产物

```bash
gh attestation verify vcam-desktop-windows-x64-v0.11.0.zip --repo bumieqwq/FrameVCam
```

## 从源码运行

```bash
# Rust 单元测试与驱动/插件构建
cargo test -p vcam-proto -p vcam-media-native -p vcam-obs-plugin -p vcam-vcam-dshow

# 桌面端 (Windows: Python 3.12 / macOS 12.7 Intel: Python 3.11)
cd desktop
pip install -r requirements-win.txt -e .   # macOS 使用 requirements-mac12.txt
python -m vcam_desktop

# 安卓端 (JDK 17 + Android SDK)
cd android
./gradlew assembleDebug
```

## 开源许可

本项目采用 [GNU General Public License v3.0 (GPL-3.0)](LICENSE) 开源；第三方开源组件、依赖及修改说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
