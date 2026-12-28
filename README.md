# FrameVCam

[English](README_EN.md) | 简体中文

开源免费无水印的安卓手机虚拟摄像头，支持 **Windows 10/11**、**macOS 12.7+ Intel** 与 **主流 Linux 发行版**、**USB 有线与 Wi-Fi 无线**、**最高 4K60 / 1080p120**、**实时自由裁剪**、**独立虚拟摄像头驱动（含 Linux PipeWire 原生免 Root 节点）** 以及 **OBS 原生低延迟插件**，DroidCam / Iriun 开源替代。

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

## 核心功能

- **Windows 双独立虚拟摄像头驱动**
  - **FrameVCam**：通用 64 位与 32 位虚拟摄像头，支持 4K60 与竖屏，兼容 Chrome、Edge、Firefox、微信、QQ、会议软件、OBS 与旧版 32 位客户端。
  - **FrameVCam (MF)**：Windows 11 原生虚拟摄像头，兼容系统自带「相机」与新版 Teams。
  - 两套驱动可单独使用或安全共存；画面全程纯内存传输、零硬盘写入，断流时自动显示彩条无信号测试卡。
- **OBS Studio 多通道接入**
  - **OBS 原生插件**：基于 Rust 构建，毫秒级低延迟、不额外占用显卡编码器、断流自动清画，内置 OBS 目录确认与一键安装向导。
  - **本地 HTTP 拉流**：免装插件即可通过本地 `19100` 端口接入 OBS 媒体源或浏览器源，支持原画直通与裁剪后输出。
  - **独立纯净窗口**：默认关闭，按需开启用于窗口捕获或副屏监看。
- **实时自由裁剪与专注监看**
  - 支持预览画布拖拽裁剪、跟随输入与跟随输出两种裁剪模式、90° 旋转、仅作用于虚拟摄像头输出的水平镜像开关、自定义分辨率与帧率，以及 `F` 键专注监看模式与中英文一键切换。
- **高性能 Rust 内核与多编码支持**
  - 支持 **H.264、HEVC 与 AV1**，桌面端可在 **Rust 硬解、Rust 软解、兼容模式** 三档之间无缝热切并自动容错回退。
- **Wi-Fi 扫码、安全加密 & 外部隧道直连**
  - 默认启用 **TLS 1.3 双向认证加密（mTLS）**（桌面端 Rust `rustls` + 安卓端 **Google Conscrypt**）与 **VU2 硬件自适应 UDP 加密**（优先硬件 `AES-128-GCM`，老设备自动回退 `ChaCha20-Poly1305`）；支持 **扫码直连（指纹锁定）**、**6 位连接码（SPAKE2，5 分钟过期/输错 5 次失效且无 IP 封禁）** 与 **电脑端点击确认（含 6 位核对码）**。
  - 支持 IPv4/IPv6 双栈监听与第三方隧道/公网 IP（Tailscale、ZeroTier、WireGuard、FRP 等）直连，内置 Windows 防火墙公用/隧道网络诊断；提供「本机回环临时明文」与全局临时明文开关（均需二次弹窗确认，重启自动恢复加密）；USB 有线内置官方工具，支持多设备选择与拔插自动重连。
- **Android 全屏沉浸专业相机端**
  - 全屏沉浸式取景（自动收起系统通知栏与导航栏，支持一键/滑动收起 App HUD 纯净监看）、双页签紧凑设置面板、横屏软键盘方向自动跟随、多镜头切换、连续弧形变焦拨盘、高倍缩放小地图、手电筒、旋转锁定与最高 40 Mbps 码率调节。
- **开源免费 · 构建可验证**
  - 基于 GPL-3.0 协议开源，无水印无订阅；所有 Release 由 GitHub Actions 从源码自动构建，附带校验和与构建溯源证明。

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

## 兼容性与测试设备说明

由于项目由个人维护且测试设备数量有限，主要在 Windows 11 搭配 NVIDIA 显卡、macOS 12.7+ Intel 以及少量 Android 机型与模拟器上完成验证，不同环境中可能存在以下差异：

- **Android 机型差异**：不同厂商手机对高帧率模式、多摄探测及 HEVC / AV1 硬编的支持程度不一。
- **PC 显卡差异**：AMD、Intel 显卡或旧版驱动的硬解行为可能存在差异；如遇花屏或解码异常，可在桌面端切换至 **Rust 软解** 或 **兼容模式**。
- **系统安全策略**：Windows 11 若开启「智能应用控制」，可能会拦截未签名的原生虚拟摄像头驱动；此时直接使用通用版 **FrameVCam** 驱动即可。
- **欢迎反馈**：如遇兼容问题，欢迎提交 Issue 并附上系统版本、手机型号、显卡型号与异常现象。

## 环境要求

- **手机端**：Android 7.0 及以上。
- **电脑端**：Windows 10/11 (x64)、macOS 12.7+ (Intel x86_64) 或主流 Linux 发行版 (x86_64)。
- **虚拟摄像头**：
  - **Windows**：推荐使用内置一键注册的 **FrameVCam** 驱动。
  - **Linux**：支持 **PipeWire 原生虚拟摄像头**（免 Root、免内核模块、兼容 Secure Boot 与 Flatpak，Chrome/Firefox/OBS 30+ 直接识别）以及 **`v4l2loopback`**（兼容老旧仅扫 `/dev/video*` 的应用）。
  - **macOS**：请先安装 **OBS Studio** 并在 OBS 内开关一次虚拟摄像机完成初始化。

## 快速开始

1. 前往 [Releases](https://github.com/bumieqwq/FrameVCam/releases) 下载对应系统的桌面端安装包与安卓 `APK`。
2. 手机安装并打开 **FrameVCam**；Windows 解压运行 `VCamDesktop.exe`，macOS 打开 `.dmg` 将 `VCamDesktop.app` 拖入「应用程序」。
   > macOS 首次打开如提示「无法验证开发者」或「已损坏」，在终端执行一次 `xattr -cr /Applications/VCamDesktop.app` 即可。
3. **连接方式**：
   - **无线**：同局域网下，电脑点 **扫码连接** → 手机扫码直连。
   - **USB 有线**：开启手机「USB 调试」并连接数据线 → 电脑点 **USB 有线** → 手机连接 `127.0.0.1:9000` 并点击播放。
4. 点击 **开启虚拟摄像头** 并在应用内选择 **FrameVCam**；如需 OBS 直连，点击 **安装 OBS 插件** 并开启 **插件直连**。

## 文档与 Wiki

- [Wiki 首页](https://github.com/bumieqwq/FrameVCam/wiki)
- [功能指南](https://github.com/bumieqwq/FrameVCam/wiki/Features-Guide)
- [虚拟摄像头与 OBS 接入](https://github.com/bumieqwq/FrameVCam/wiki/Virtual-Camera-and-OBS)
- [简洁架构说明](https://github.com/bumieqwq/FrameVCam/wiki/Architecture)
- [常见问题与兼容性](https://github.com/bumieqwq/FrameVCam/wiki/FAQ-and-Troubleshooting)

## 校验构建产物

```bash
gh attestation verify vcam-desktop-windows-x64-v0.14.0.zip --repo bumieqwq/FrameVCam
```

## 从源码运行

```bash
# Rust 单元测试
cargo test -p vcam-proto -p vcam-media-native -p vcam-obs-plugin -p vcam-vcam-pipewire -p vcam-vcam-dshow

# 桌面端 (Windows: Python 3.12 / macOS 12.7 Intel: Python 3.11 / Linux: Python 3.11–3.14)
cd desktop
pip install -r requirements-win.txt -e .   # macOS 用 requirements-mac12.txt；Linux 用 requirements-linux.txt
python -m vcam_desktop

# Linux 源码一键构建 / 安装（也可直接使用 packaging/linux/arch/PKGBUILD 或 packaging/flatpak/）
make -f packaging/linux/Makefile build
make -f packaging/linux/Makefile test
sudo make -f packaging/linux/Makefile install PREFIX=/usr/local

# 安卓端 (JDK 17 + Android SDK)
cd android
./gradlew assembleDebug
```

## 开源许可

本项目采用 [GNU General Public License v3.0 (GPL-3.0)](LICENSE) 开源；第三方开源组件、参考实现与修改说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
