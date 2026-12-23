# Changelog

All notable changes to FrameVCam (VCam) are documented here.

## [0.14.1] - 2026-12-28
- **新增同端口 UDP-TLS 控制信道自动回退（兼容 KCP/QUIC 透明代理）**：当第三方虚拟组网（如 EasyTier 开启 KCP/QUIC 代理）导致 TCP 握手黑洞时，安卓端会在 2.5 秒内自动无感切换至同端口可靠 UDP 承载完整 TLS 1.3 双向认证与加密媒体传输，同时保持局域网、USB 有线与纯 TCP 端口转发（如 FRP）零退化。
- **安卓分流 VPN 路由与心跳看门狗**：私网/隧道地址在默认网络拨号失败时自动匹配最长前缀 VPN/Wi-Fi 网络，并新增客户端心跳看门狗与分阶段连接诊断，彻底消除透明代理假连接导致的静默卡死。
- **桌面端虚拟组网识别、防火墙诊断修复与代理安全加固**：完善 EasyTier 等主流虚拟组网网卡识别，修复防火墙诊断按钮崩溃与系统防火墙已关闭时的误报，新增代理 TUN 与第三方安全软件排查提示；加固本地代理改写源地址场景下的加密防降级与 NAT 漂移容错。

## [0.14.0] - 2026-12-28
- **全平台默认 TLS 1.3 双向认证加密与硬件自适应 UDP 加密**：桌面端基于 Rust `rustls`、安卓端引入 Google Conscrypt，实现 Android 7.0–16 原生 TLS 1.3 双向证书校验；UDP 媒体流升级为硬件自适应加密协议，双端支持硬件指令时优先启用 `AES-128-GCM`，老旧设备自动回退 `ChaCha20-Poly1305`。
- **三种安全授权方式与防抢占隔离**：支持扫码直连、6 位连接码与电脑端点击确认三种配对方式；连接码默认不生成、5 分钟自动过期、输错 5 次失效且不封禁 IP，未认证连接不会打断正在进行的推流。
- **加密开关自动同步与防忘记保护**：默认始终开启加密，电脑端支持独立切换本机回环临时明文或全局临时明文，均需二次确认且重启自动恢复；手机端支持通过扫码、连接协商与实时控制自动同步电脑端加密设置，减少双端配置不一致导致的连接失败。
- **双栈监听与第三方虚拟组网兼容**：支持 IPv4/IPv6 双栈监听与虚拟组网地址发现、二维码外部映射地址填写、隧道安全分片与 Windows 防火墙检测放行，并加固本地 OBS HTTP 服务防跨源访问。

## [0.13.0] - 2026-12-26
- **全面支持主流 Linux 发行版**：提供 `.deb`、`.rpm`、FUSE3 `AppImage`（免 `libfuse2`）、`PKGBUILD`、Flatpak、便携压缩包与源码包，兼容主流桌面环境并保持 `GLIBC <= 2.35` 跨发行版基线。
- **Linux 免 root PipeWire 原生虚拟摄像头与 OBS 32.1 兼容**：新增纯 Rust 运行期加载 `libpipewire-0.3` 的 `Video/Source` 虚拟摄像头后端（兼容 Wayland 与 Secure Boot，无需内核模块即可工作，同时保留 `v4l2loopback` 无缝回退）；桌面端自动发现原生 / Flatpak / Snap 版 OBS 并通过真实 OBS Studio 32.1.0 ABI 与内存安全实测。
- **全系列软件品牌图标统一（Windows / macOS / Linux / Android）**：全平台统一采用 Obsidian Minimal 暗黑蓝框相机品牌图标，完整覆盖 Windows `.exe` 多尺寸 `.ico` 与任务栏、macOS `.app` Retina `.icns`、Linux 桌面图标及 Android 自适应启动图标（含 Android 13+ 主题单色图标）。
- **Linux 二维码弹窗独立拖动与扫码自动关闭**：将二维码连接窗口改为独立非模态顶层浮窗，解决 Linux GNOME/Mutter 下无法单独拖动的问题，支持重复点击单例刷新与中英文热切换，并在手机扫码完成握手后自动关闭二维码窗口。
- **Linux 底层并发与内存安全加固**：新增 POSIX `/dev/shm` `fstat` 尺寸防 `SIGBUS` 校验与自动清理、PipeWire 实时回调无阻塞 O(1) 缓冲交换与 PyO3 GIL 释放，原生模块经 Valgrind 零错误零泄漏验证。

## [0.12.1] - 2026-12-25
- **桌面端全量网卡实时发现与 USB 扫码直连优化**：Windows 端改用系统原生 `GetAdaptersAddresses` 并联合 `QNetworkInterface` / 多源合并，彻底解决漏网卡、中文网卡乱码、多 IP 丢失及热插拔不刷新问题；正确识别带网关的外部虚拟交换机，始终在列表末尾保留 `127.0.0.1` 并在启用 USB 有线通道后自动切至 `127.0.0.1` 方便直接扫码连接。
- **桌面端监听端口冲突加固与下拉白边根治**：修复 Windows 下监听端口可能被静默复用的问题，冲突时明确提示；修复桌面端全部下拉列表在 Windows 下的四周白边与圆角杂色，自适应展开完整长网卡名。
- **Android 挖孔屏与多分辨率全面适配**：新增多分辨率与挖孔避让几何引擎，彻底消除 `18:9`–`21:9` 挖孔屏顶栏骑缝割裂、高倍变焦小全览框遮挡顶栏/状态条、以及横屏弹出停靠/悬浮键盘时背景控件杂乱与图标角度停滞问题。

## [0.12.0] - 2026-12-25
- **跨端全新暗黑简约工作台（Obsidian Minimal）**：桌面端与 Android 端全面统一炭黑小圆角风格、等高极简控件与清晰的层级分区；桌面端支持紧凑小窗平滑自适应与 `F` 键专注监看模式，精简冗余提示并修复多项弹窗、状态显示与布局裁切问题。
- **双端中英文双语支持**：桌面端新增顶栏 `EN`/`中` 实时热切换并持久化配置；Android 端全面支持中英文随系统自动切换，消除全部残留硬编码文案。
- **Android 全屏沉浸监看与交互升级**：默认沉浸式隐藏系统顶部通知栏与底部导航栏（边缘轻滑临时呼出），支持一键或上下滑动收起 App 自身 HUD 进入纯净监看；设置面板升级为「连接 / 画面」双页签并新增可滚动边缘渐隐箭头提示。
- **修复 Android 横屏软键盘方向不跟随**：横持手机输入电脑 IP/端口时软键盘自动按手机朝向正向弹出（即使关闭系统自动旋转也生效）并自动避让防遮挡，直播推流期间保持零中断锁定。

## [0.11.2] - 2026-12-25
- **品牌升级为 FrameVCam**：桌面端、安卓端、独立虚拟摄像头设备名与 OBS 来源名统一升级为 **FrameVCam**，保持旧版升级兼容。
- **修复虚拟摄像头兼容性并新增 32 位支持**：彻底解决浏览器（Chrome / Edge / Firefox）、微信、QQ 与会议软件选择虚拟摄像头时转圈不出画的问题；一次安装同时支持 64 位与 32 位软件，且与 OBS 插件直连互不冲突。
- **新增 Windows 11 原生虚拟摄像头驱动**：可选注册 **FrameVCam (MF)** 原生驱动，支持 Windows 11 自带「相机」与新版 Teams，可与通用驱动安全共存；画面全程纯内存传输、零硬盘写入，断流时统一显示电视无信号彩条测试卡。
- **全新 OBS 插件安装确认向导**：自动识别运行中、已安装或便携版 OBS 目录并由用户确认，支持按需提权安装或打开插件文件夹手动复制。
- **稳定性与多线程安全加固**：全面加固虚拟摄像头驱动、OBS 插件与桌面端并发读写安全，避免动态切换分辨率或长时间高帧率运行时的画面撕裂与异常退出。

## [0.11.1] - 2026-12-25
- **纯内存传输零硬盘写入**：Windows 11 原生虚拟摄像头驱动升级为纯内存共享传输，彻底消除硬盘写入损耗。
- **统一彩条无信号待机画面**：两套 Windows 虚拟摄像头驱动在断流或待机时均自动显示电视无信号彩条测试卡。

## [0.11.0] - 2026-12-25
- **新增 Windows 11 原生虚拟摄像头驱动**：新增 **FrameVCam (MF)**，支持 Windows 11 自带「相机」与新版 Teams，支持 4K60 与竖屏输出，可与通用驱动安全共存。

## [0.10.2] - 2026-12-25
- **新增 32 位虚拟摄像头支持**：一次安装同时部署 64 位与 32 位虚拟摄像头驱动，全面兼容旧版 32 位微信、QQ 与传统视频软件。

## [0.10.1] - 2026-12-25
- **品牌与设备名升级为 FrameVCam**：桌面端、安卓端、虚拟摄像头与 OBS 来源名统一更名为 **FrameVCam**。
- **修复浏览器与主流软件转圈不出画问题**：全面重构虚拟摄像头协商与状态机，兼容 Chrome / Edge / Firefox、微信、QQ、会议软件与 OBS，并与 OBS 插件直连隔离互不冲突。
- **全新 OBS 插件安装确认向导**：自动探测 OBS 目录并支持用户确认、提权安装及手动安装引导。

## [0.10.0] - 2026-12-24
- **OBS 原生插件直连**：新增轻量级 OBS 插件（支持 Windows / macOS），低延迟无损直连，零额外显卡编码占用，支持桌面端一键安装。
- **Windows 独立虚拟摄像头驱动**：内置「VCam Virtual Camera」独立驱动，无需依赖 OBS 即可支持最高 4K60 与竖屏输出，且与 OBS 虚拟摄像头互不冲突。
- **画质、帧率与性能升级**：桌面端默认启用高性能 Rust 内核，支持 H.264 / HEVC / AV1 硬解与切换；优化 USB 有线即插即用体验。
- **体验与问题修复**：修复输入断开后画面定格、手机端无法切换 40M 码率及 OBS 拉流延迟偏高等问题；新增仅针对虚拟摄像头输出的水平镜像开关。

## [0.9.4] - 2026-12-24
- 新增仅作用于虚拟摄像头输出的水平镜像开关（默认关闭）。
- 修复输入断开后桌面预览与纯净窗口画面定格的问题。
- 大幅降低 OBS 本地拉流（TS / MJPEG）延迟并稳定高帧率输出。
- 修复安卓端无法切换 40M 码率档位的问题。

## [0.9.3] - 2026-12-24
- 修复高分辨率升档切换时硬解偶发回落到软解的问题。

## [0.9.2] - 2026-12-24
- 优化 4K 画面裁剪、旋转与缩放性能，大幅降低高分辨率下的 CPU 与内存占用。

## [0.9.1] - 2026-12-24
- 桌面端默认启用高性能 Rust 解码内核，支持在界面切换解码模式并自动容错回退。
- 修复在线切换编码或参数时的偶发卡顿与状态刷新延迟。

## [0.9.0] - 2026-12-24
- 引入 Rust 高性能加速内核，显著提升 4K 画面处理速度与弱网 UDP 抗丢包恢复能力。
- 新增 H.264 / HEVC / AV1 多编码自动协商与切换支持。
- 全面优化 USB 有线模式，支持热插拔自动重连、多设备选择并内置官方 ADB。

## [0.8.1] - 2026-12-23
- 修复 macOS 12.7 Intel 打开应用提示「已损坏」及系统兼容性问题。
- macOS 发行包升级为标准 `.dmg` 安装镜像，并附带首次打开引导说明。

## [0.8.0] - 2026-12-23
- Switched license to GNU General Public License v3.0 (`GPL-3.0`).
- Added GitHub Actions CI/CD workflows for automated Windows, macOS Intel, and Android builds with SHA256 checksums and SLSA build provenance attestations.
- Added minimalist README with quick-start guide and UI previews.

## [0.7.5] - 2026-12-23
- Added automatic output FPS sync (up to 240 FPS) in Match Input (`跟随输入`) mode.

## [0.7.4] - 2026-12-23
- Added Match Input (`跟随输入`) crop mode with automatic output resolution sync alongside Match Output (`跟随输出`).

## [0.7.3] - 2026-12-23
- Fixed Match Output (`跟随输出`) crop selection to always maximize the centered inscribed region without progressive shrinking.

## [0.7.2] - 2026-12-23
- Improved high-frame-rate multi-camera compatibility and adaptive session selection across resolutions.

## [0.7.1] - 2026-12-23
- Added one-click USB wired tunnel button (`USB 有线`) in Desktop top bar with multi-device auto-selection.
- Improved high-FPS session fallback stability and encoder configuration resilience.

## [0.7.0] - 2026-12-23
- Added dynamic high-frame-rate probing and Camera2 high-speed video support.
- Added windowless background OBS local stream server (`/cropped.mjpg`, `/view`, `/cropped.ts`, `/raw.ts`) and opt-in Clean Feed output window.

## [0.6.0] - 2026-12-23
- Added hybrid UDP + TCP transport with automatic fallback, AIMD adaptive bitrate control, camera preemption standby card, custom virtual camera resolutions, and redesigned Dual-Tab Desktop UI & Android Cinema HUD.

## [0.5.0] - 2026-12-23
- Added real-time RTT latency & packet-loss indicators, landscape spec badge rotation, improved zoom dial gestures, and double-tap minimap refresh.

## [0.4.0] - 2026-12-23
- Switched Android preview to zero-distortion `AutoFitTextureView`, improved gravity-based rotation under screen rotation lock, and stabilized bidirectional sync.

## [0.3.0] - 2026-12-23
- Added continuous logarithmic arc zoom dial, draggable high-zoom minimap, named network adapter picker, and play/stop action button.

## [0.2.0] - 2026-12-23
- Added darkroom Android camera UI, auto/manual rotation modes, dynamic lens capability discovery, and live stream hot-reconfiguration.

## [0.1.0] - 2026-12-23
- Initial cross-platform wireless Android-to-PC virtual webcam with adjustable ROI crop canvas and offline QR pairing.
