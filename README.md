<h1 align="center">FrameVCam</h1>

<div align="center">
  <img src="assets/logo.png" width="128" height="128" alt="FrameVCam Logo" />
  <p>
    <a href="README_EN.md">English</a> | 简体中文
  </p>
  <p>
    开源免费、无水印的安卓手机虚拟摄像头与 OBS 低延迟直连工具，支持最高 4K60 / 1080p120、实时自由裁剪与独立虚拟摄像头驱动，DroidCam / Iriun 开源替代。
  </p>
  <p>
    <a href="https://github.com/bumieqwq/FrameVCam/actions/workflows/ci.yml"><img src="https://github.com/bumieqwq/FrameVCam/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
    <a href="https://github.com/bumieqwq/FrameVCam/releases"><img src="https://img.shields.io/github/v/release/bumieqwq/FrameVCam" alt="Release" /></a>
    <a href="https://github.com/bumieqwq/FrameVCam/wiki"><img src="https://img.shields.io/badge/Docs-Wiki-2f81f7" alt="Wiki" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPLv3-blue.svg" alt="License: GPL v3" /></a>
  </p>
</div>

## 支持平台

- **Android**：Android 7.0 及以上
- **Windows**：Windows 10 / 11 x64，内置 64/32 位通用虚拟摄像头与 Windows 11 原生 MF 驱动
- **Linux**：主流 x64 发行版，支持免 Root 的 PipeWire 原生虚拟摄像头与 `v4l2loopback`
- **macOS**：macOS 12.7 及以上 Intel x86_64，配合 OBS 虚拟摄像机输出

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

## 核心功能

- **多平台独立虚拟摄像头**
  - **Windows 双独立驱动**：通用 **FrameVCam** 驱动兼容 Chrome、Edge、Firefox、微信、QQ、会议软件、OBS 及 32 位客户端；**FrameVCam (MF)** 原生驱动适配 Windows 11 系统相机与新版 Teams，支持 4K60 与竖屏，断流自动显示彩条测试卡。
  - **Linux 免 Root 输出**：内置 PipeWire 原生虚拟摄像头节点，无需内核模块即可被浏览器与 OBS 30+ 直接识别，同时兼容 `v4l2loopback`。
- **OBS Studio 多通道低延迟接入**
  - **OBS 原生插件**：Rust 构建，毫秒级延迟、零额外显卡编码占用、断流自动清画，内置一键安装向导。
  - **本地 HTTP 拉流与纯净窗口**：免装插件即可通过本地 `19100` 端口接入 OBS 媒体源或浏览器源，并可按需开启无边框纯净窗口。
- **实时自由裁剪与监看工作台**
  - 画布拖拽裁剪、跟随输入或跟随输出比例、90° 旋转、独立虚拟摄像头水平镜像、自定义分辨率帧率、`F` 键专注监看以及中英文实时切换。
- **高性能 Rust 内核与多编码支持**
  - 支持 **H.264、HEVC 与 AV1**，桌面端可在 **Rust 硬解、Rust 软解、兼容模式** 之间无缝热切并自动容错回退。
- **Wi-Fi 扫码、USB 有线与加密传输**
  - 默认启用 TLS 1.3 双向认证与硬件自适应加密传输，支持扫码、6 位连接码与电脑端点击确认三种配对方式，电脑端加密开关变更后手机端可自动同步。内置弱网抗丢包与 USB 有线一键配置，兼容 IPv4/IPv6 与第三方虚拟组网工具直连。
- **Android 全屏沉浸相机端**
  - 全屏沉浸式取景与可收起纯净 HUD、双页签紧凑面板、横屏软键盘自动跟随、多镜头切换、连续弧形变焦拨盘、高倍缩放小地图、手电筒、旋转锁定与最高 40 Mbps 码率调节。

## 输出方式速查

| 使用场景 | 推荐方式 | 特点 |
| --- | --- | --- |
| **OBS Studio 低延迟直连** | **OBS 原生插件** | 1–3 ms 级延迟、零额外显卡编码占用、断流自动清画 |
| **浏览器、微信、QQ、会议与 32 位应用** | **FrameVCam 驱动** | 通用兼容性最广，支持 4K60 与竖屏 |
| **Windows 11 自带相机 / 新版 Teams** | **FrameVCam (MF) 驱动** | Windows 11 原生支持、纯内存零落盘、彩条待机卡 |
| **OBS 免装插件拉流** | **本地 HTTP 拉流** | 支持 `/raw.ts` 原画直通与 `/cropped.mjpg`、`/cropped.ts` 裁剪拉流 |

## 性能参考

| 场景 / 通道 | 1080p60 | 1080p120 | 4K60 |
| --- | ---: | ---: | ---: |
| **OBS 原生插件** | **1.02 ms** | **0.95 ms** | **2.24 ms** |
| **独立虚拟摄像头** | **1.41 ms** | **1.37 ms** | **3.31 ms** |
| **OBS 本地拉流**（硬编） | 38.2 ms | 21.0 ms | 48.3 ms |
| **OBS 本地拉流**（软编回退） | 38.3 ms | — | 47.5 ms |
| **解码与变换单核 CPU 占用** | ~10.7% | ~24–27% | ~10–12% |

- **测试设备**：Windows 11 / AMD Ryzen 9 9955HX / RTX 5070 Ti Laptop GPU；Xiaomi 14 Pro 与 Android 模拟器。
- **免责声明**：以上数据仅代表上述测试设备与当前环境下的单次实测结果，实际延迟、帧率与资源占用会因硬件配置、网络/USB 环境与输出设置而有所不同，仅供参考。

## 快速开始

1. 前往 [Releases](https://github.com/bumieqwq/FrameVCam/releases) 下载对应系统的桌面端安装包与安卓 `APK`。
2. 手机安装并打开 **FrameVCam**；Windows 解压运行 `VCamDesktop.exe`，macOS 打开 `.dmg` 将 `VCamDesktop.app` 拖入「应用程序」。
   > macOS 首次打开如提示无法验证开发者或已损坏，在终端执行一次 `xattr -cr /Applications/VCamDesktop.app` 即可。
3. **连接方式**：
   - **无线**：同局域网下，电脑点 **扫码** → 手机扫码直连，或使用 6 位连接码 / 电脑端点击确认配对。
   - **USB 有线**：开启手机 USB 调试并连接数据线 → 电脑点 **USB** → 手机扫码或连接 `127.0.0.1:9000` 并点击播放。
4. 点击 **开启虚拟摄像头** 并在应用内选择 **FrameVCam**；如需 OBS 直连，点击 **安装插件** 并开启 **共享内存直连**。

## 兼容性与测试设备说明

本项目由个人维护且测试设备数量有限，主要在 Windows 11 搭配 NVIDIA 显卡、macOS 12.7+ Intel 以及少量 Android 机型与模拟器上完成验证：

- **Android 机型差异**：不同厂商手机对高帧率模式、多摄探测及 HEVC / AV1 硬编的支持程度不一。
- **PC 显卡差异**：AMD、Intel 显卡或旧版驱动的硬解行为可能存在差异；如遇花屏或解码异常，可在桌面端切换至 **Rust 软解** 或 **兼容模式**。
- **系统安全策略**：Windows 11 若开启智能应用控制，可能会拦截未签名的原生虚拟摄像头驱动；此时直接使用通用版 **FrameVCam** 驱动即可。

## 安全与网络免责声明

- **开源现状与加密边界**：本项目为个人维护的开源软件，按 GPL-3.0 协议按现状提供，不附带任何明示或默示担保。内置加密与配对机制用于日常传输保护与基础访问控制，未经第三方机构安全审计，请结合自身场景自行评估使用。
- **公网与跨网连接风险自担**：本软件面向局域网与本地 USB 场景，不内置内网穿透或中继服务。如用户自行将监听端口暴露至公网，或配合第三方组网、端口转发工具跨网使用，由此产生的端口扫描、未授权访问、流量泄露或其他网络风险均由使用者自行承担。
- **临时明文模式**：手动开启本机回环明文或关闭全局加密仅用于受信任环境的临时排查，关闭期间传输内容不受加密保护，重启软件后自动恢复加密。
- **合规使用**：使用摄像头采集与传输时请遵守当地法律法规并尊重他人隐私。

## 文档与 Wiki

- [Wiki 首页](https://github.com/bumieqwq/FrameVCam/wiki)
- [功能指南](https://github.com/bumieqwq/FrameVCam/wiki/Features-Guide)
- [虚拟摄像头与 OBS 接入](https://github.com/bumieqwq/FrameVCam/wiki/Virtual-Camera-and-OBS)
- [简洁架构说明](https://github.com/bumieqwq/FrameVCam/wiki/Architecture)
- [常见问题与兼容性](https://github.com/bumieqwq/FrameVCam/wiki/FAQ-and-Troubleshooting)

## 校验构建产物

```bash
gh attestation verify vcam-desktop-windows-x64-v0.14.1.zip --repo bumieqwq/FrameVCam
```

## 从源码运行

```bash
# Rust 单元测试
cargo test -p vcam-proto --features security
cargo test -p vcam-proto -p vcam-media-native -p vcam-obs-plugin -p vcam-vcam-pipewire -p vcam-vcam-dshow

# 桌面端 (Windows: Python 3.12 / macOS 12.7 Intel: Python 3.11 / Linux: Python 3.11–3.14)
cd desktop
pip install -r requirements-win.txt -e .   # macOS 用 requirements-mac12.txt；Linux 用 requirements-linux.txt
python -m vcam_desktop

# Linux 源码一键构建 / 安装
make -f packaging/linux/Makefile build
make -f packaging/linux/Makefile test
sudo make -f packaging/linux/Makefile install PREFIX=/usr/local

# 安卓端 (JDK 17 + Android SDK)
cd android
./gradlew assembleDebug
```

## 开源许可

本项目采用 [GNU General Public License v3.0 (GPL-3.0)](LICENSE) 开源；第三方开源组件、参考实现与修改说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
