# FrameVCam

[English](README_EN.md) | 简体中文

开源免费无水印的安卓手机虚拟摄像头，支持 **Windows 10/11 (x64)** 与 **macOS 12.7+ (Intel x86_64)**、**USB 有线 / Wi-Fi 无线**、**最高 4K60 / 1080p120**、**实时自由裁剪**、**双独立虚拟摄像头驱动**（64+32 位 DirectShow + Windows 11 原生 Media Foundation 纯内存驱动）以及 **Rust 低延迟 OBS 原生插件**，DroidCam / Iriun 开源替代。

> `FrameVCam` 为项目与虚拟摄像头设备展示名；为保持最大升级与脚本兼容性，可执行程序、安装包与底层组件沿用 `VCamDesktop.exe` / `VCamDesktop.app` / `vcam_obs.dll` / `vcam_virtualcam64.dll` / `vcam_virtualcam32.dll` / `vcam_mf_source64.dll` / `com.vcam.android` 命名。

[![CI](https://github.com/bumieqwq/FrameVCam/actions/workflows/ci.yml/badge.svg)](https://github.com/bumieqwq/FrameVCam/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/bumieqwq/FrameVCam)](https://github.com/bumieqwq/FrameVCam/releases)
[![Wiki](https://img.shields.io/badge/Docs-Wiki-2f81f7)](https://github.com/bumieqwq/FrameVCam/wiki)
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

## 功能全景

- **双独立 Windows 虚拟摄像头驱动（可独立安装或安全共存）**
  - **`FrameVCam`（经典 64+32 位 DirectShow）**：一次 UAC 同时部署并注册 `vcam_virtualcam64.dll` 与 WOW64 `vcam_virtualcam32.dll`，原生支持 `NV12 / YUY2 / I420 / RGB24 / RGB32`、4K60 与竖屏 `1080×1920`，全面兼容 Chrome / Edge / Firefox、微信、QQ、会议软件、OBS 及旧版 32 位客户端。
  - **`FrameVCam (MF)`（Windows 11 原生 Media Foundation）**：L2 系统级常驻驱动，原生支持 Windows 11 自带「相机」UWP、系统设置与新版 MSIX Teams；采用 **100% 纯内存跨会话共享内存（`Global\VCamMfShmV1`，0 字节 SSD 硬盘写入）**，断流时与 DirectShow 统一输出广电级 **SMPTE 七彩电视无信号测试卡**。
  - **智能双路共存**：桌面端选择「自动」时可无感同时向两路驱动喂流（运行时零管理员权限需求，另有短命 UAC 预建纯内存通道一键兜底）。
- **OBS Studio 多通道接入**
  - **Rust 原生插件直连 (`vcam_obs.dll` / `libvcam_obs.dylib`)**：零 Qt 依赖，直读无锁三缓冲共享内存，1–3 ms 级延迟、零额外 GPU 编码占用、断流 `<1 ms` 自动清画；内置运行中/常见/便携版 OBS 目录确认向导与 UAC 自动安装。
  - **免插件 HTTP 本地拉流**：内置 `127.0.0.1:19100` 服务，提供 `/raw.ts`（零重编直通）、`/cropped.ts`（NVENC/软编 H.264 MPEG-TS）、`/cropped.mjpg` 与 `/view`（浏览器源自动重连）。
  - **可选独立纯净画面窗口（Clean Feed）**：默认关闭，按需开启用于窗口捕获或副屏监看。
- **实时自由裁剪与图像变换**
  - 交互式拖拽框选 ROI，支持 **跟随输入 (`match_input`)** 与 **跟随输出 (`match_output`)** 两种裁剪模式、90° 旋转、**仅针对虚拟摄像头输出的水平镜像开关**、自定义输出分辨率/FPS。
- **高性能 Rust 内核与多编码硬解**
  - 桌面端默认启用纯 Rust `vcam_core`（SIMD 裁剪/旋转/YUV 转换 + Reed-Solomon 抗丢包 + MPEG-TS 封装 + 无锁共享内存），支持 **H.264 / HEVC / AV1** 硬件解码与 **NVIDIA NVDEC 硅片硬件裁缩**。
  - 内置三级自动容错切换：**`rust_native`（Rust 硬解）→ `rust_sw`（Rust 软解）→ `compat_pyav`（PyAV 兼容硬解）**，支持直播中无缝热切。
- **无线扫码 & USB 有线即插即用**
  - **Wi-Fi 无线**：离线二维码扫码一键配对，支持 TCP 控制 + UDP 媒体双通道与 RS-FEC 抗丢包自动回落。
  - **USB 有线**：内置官方 SHA256 校验版 `adb`，自动复用隧道、热插拔重连并支持多设备选择。
- **Android 暗房专业相机端**
  - 基于 Camera2 + MediaCodec，支持前后摄切换、连续对数弧形变焦拨盘、高倍缩放小地图、手电筒、自动/手动旋转锁定、高帧率（60/120fps）能力探测与实时码率调节（最高 40 Mbps）。
- **开源免费 · 安全可验证**
  - GPL-3.0 开源、无水印无订阅；所有 Release 由 GitHub Actions 从源码自动构建，附带 `SHA256SUMS.txt`、SLSA 构建溯源证明、`LICENSE` 与 `THIRD_PARTY_NOTICES.md`。

## 输出通道选型速查

| 使用场景 | 推荐通道 | 延迟 / 资源特性 |
| --- | --- | --- |
| **OBS Studio 极致低延迟（推荐）** | **OBS 原生插件 (`vcam_obs.dll`)** | **~0.95–2.24 ms** · `0% NVENC` · 断流自动清画 |
| **浏览器 / 微信 / QQ / 会议软件 / 32 位应用** | **`FrameVCam`（DirectShow 64+32 位）** | **~1.41–3.31 ms** · 原生支持 4K60 / 竖屏 · 零冲突 |
| **Windows 11 自带相机 UWP / 新版 Teams** | **`FrameVCam (MF)`（Win11 原生驱动）** | 纯内存 0 字节硬盘写入 · 系统级常驻 · SMPTE 待机卡 |
| **免装插件、纯 OBS 媒体源（无需裁剪）** | **HTTP `/raw.ts`**（网络缓存设 `0 MB`） | 零重编直通，兼容 H.264 / HEVC |
| **免装插件、纯 OBS 媒体源/浏览器源（需裁剪）** | **`<=1080p60` 用 `/cropped.mjpg`；高规格用 `/cropped.ts`** | 内置 Singleflight 缓存与 `libx264` 软编兜底 |

## 性能与稳定性参考

| 场景 / 通道 | 1080p60 | 1080p120 | 4K60 |
| --- | ---: | ---: | ---: |
| **OBS 原生插件** (`vcam_obs.dll`) | **1.02 ms** | **0.95 ms** | **2.24 ms** |
| **独立虚拟摄像头** (`FrameVCam`) | **1.41 ms** | **1.37 ms** | **3.31 ms** |
| **OBS 本地拉流** (`/cropped.ts` NVENC) | 38.2 ms | 21.0 ms | 48.3 ms |
| **纯软编回退** (`/cropped.ts` `libx264`) | 38.3 ms | — | 47.5 ms |
| **解码与变换单核 CPU 占用** | ~10.7% | ~24–27% | ~10–12% |

- **测试设备**：Windows 11 / AMD Ryzen 9 9955HX / RTX 5070 Ti Laptop GPU；Android 手机（Xiaomi 14 Pro）与 Android 模拟器。
- **稳定性验证（`v0.11.2`）**：C++ MF 200 轮生命周期与 4 线程并发风暴 `DllCanUnloadNow == S_OK`（句柄增量 `0`、私有内存增量 `0.00 MiB`）；内核 `GetProcessIoCounters` 实证纯内存共享内存 `20.86 GiB` 4K 写入磁盘增量 **`0 字节`**；四路并发长稳（1080p120 60s / 4K60 20s）稳态零泄漏。
- **免责声明**：以上数据仅代表上述测试设备与当前环境下的单次实测结果，实际延迟、帧率与资源占用会因硬件配置、网络/USB 环境、驱动版本及输出设置而有所不同，仅供参考。

## 兼容性与测试设备说明

由于项目由个人维护且**测试设备数量有限**（目前主要在 Windows 11 x64 + NVIDIA GPU、macOS 12.7+ Intel 与少量 Android 机型及模拟器上完成实测），在不同环境中可能会遇到一定兼容性差异：

- **Android 端差异**：不同品牌/厂商手机对 Camera2 高帧率（60/120fps）、物理多摄探测、HEVC/AV1 硬编的支持程度不一。
- **PC 显卡与驱动差异**：AMD / Intel 核显或旧版驱动在硬解行为上可能与 NVIDIA NVDEC 不同；若遇花屏或解码异常，可在桌面端切换至 **`rust_sw`（软解）** 或 **`compat_pyav`（兼容模式）**。
- **系统安全策略**：Windows 11 若启用「智能应用控制（Smart App Control）」或企业 WDAC 策略，可能会拦截未签名的原生 MF 驱动（错误码 `0x80070005`），此时可直接使用经典 DirectShow **`FrameVCam`** 驱动。
- **欢迎反馈**：如遇兼容问题，欢迎提交 Issue 并附上系统版本、手机型号/Android 版本、显卡型号与异常现象，帮助项目持续完善兼容性。

## 环境要求

- **手机端**：Android 7.0 及以上。
- **电脑端**：Windows 10/11 (x64) 或 macOS 12.7+ (Intel x86_64)。
- **虚拟摄像头**：
  - **Windows**：推荐使用桌面端内置一键注册的 **FrameVCam**（64+32 位 DirectShow）与可选 **FrameVCam (MF)**（Windows 11），同时兼容 OBS 虚拟摄像头与 UnityCapture。
  - **macOS**：安装 **OBS Studio** 并先在 OBS 内开关一次虚拟摄像机完成初始化。

## 快速开始

1. 前往 [Releases](https://github.com/bumieqwq/FrameVCam/releases) 下载对应系统的桌面端安装包与安卓 `APK`。
2. 手机安装并打开 **FrameVCam**；Windows 解压运行 `VCamDesktop.exe`，macOS 打开 `.dmg` 将 `VCamDesktop.app` 拖入「应用程序」。
   > macOS 首次打开如提示「无法验证开发者」或「已损坏」，在终端执行一次 `xattr -cr /Applications/VCamDesktop.app` 即可。
3. **连接方式**：
   - **无线**：同局域网下，电脑点「扫码连接」→ 手机扫码直连。
   - **USB 有线**：开启手机「USB 调试」并连接数据线 → 电脑点「USB 有线」→ 手机输入 `127.0.0.1:9000` 点击播放。
4. 点击 **「开启虚拟摄像头」** 并在浏览器/会议/OBS 中选择 **FrameVCam**（Windows 11 相机 UWP 可注册并选择 **FrameVCam (MF)**）；如需 OBS 原生直连，点击 **「安装 OBS 插件」** 确认 OBS 目录并开启 **「插件直连」**。

## 文档与 Wiki

- [Wiki 首页](https://github.com/bumieqwq/FrameVCam/wiki)
- [功能详解（连接、裁剪、解码与安卓端）](https://github.com/bumieqwq/FrameVCam/wiki/Features-Guide)
- [虚拟摄像头双驱动与 OBS 接入指南](https://github.com/bumieqwq/FrameVCam/wiki/Virtual-Camera-and-OBS)
- [简洁架构文档](https://github.com/bumieqwq/FrameVCam/wiki/Architecture)
- [常见问题与兼容性排查](https://github.com/bumieqwq/FrameVCam/wiki/FAQ-and-Troubleshooting)

## 校验构建产物

```bash
gh attestation verify vcam-desktop-windows-x64-v0.11.2.zip --repo bumieqwq/FrameVCam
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

本项目采用 [GNU General Public License v3.0 (GPL-3.0)](LICENSE) 开源；所有第三方开源组件、参考实现、修改说明与许可证兼容性声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
