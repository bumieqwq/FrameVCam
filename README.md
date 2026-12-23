# VCam

将安卓手机摄像头通过局域网无线转化为电脑虚拟摄像头，并在电脑端通过**可调整裁剪框（ROI）**实时框选虚拟摄像头输出画面的轻量化跨平台工具。

## 核心特性

- **低延迟无线传输（TCP + H.264）**：安卓端通过 `Camera2 + MediaCodec` 硬件零拷贝编码 H.264，手机省电不发烫，局域网延迟约 80–150ms。
- **便捷连接方式**：支持手机端手动输入电脑 `IP:端口`（自动记忆历史），或**扫描电脑端二维码一键直连**（纯离线 ZXing，不依赖 Google Play 服务）；同时提供 `adb reverse` USB 有线应急脚本。
- **桌面端可调裁剪框（ROI）**：半透明遮罩 + 拖拽移动 + 八方向手柄缩放，支持锁定 `16:9` / `4:3` / `1:1` 或自由比例、90° 旋转、水平镜像、等比补黑边/填充适配。
- **跨平台桌面端（Python）**：同时适配 **Windows** 与 **macOS 12.7 x86_64 (Intel)**，刻意不依赖 OpenCV 以避免老 Mac 动态库冲突。
- **工程化与零 Emoji UI**：全双端图标统一源自 [Material Symbols (Iconify)](https://icon-sets.iconify.design/material-symbols/) 矢量图标，内置自动化校验阻断 Emoji 混入。

## 目录结构

```text
vcam/
├── assets/icons/         # Material Symbols 图标清单（单一真相源）
├── docs/                 # 架构、协议、平台开发与排障文档体系
├── scripts/              # 图标同步脚本、ADB 有线兜底脚本
├── desktop/              # Python 桌面端（PySide6 + PyAV + NumPy + Pillow + pyvirtualcam）
└── android/              # 安卓端 App（Kotlin + Camera2 + MediaCodec + ZXing）
```

## 快速导航文档

- [系统架构设计](docs/architecture.md)
- [VCAM v1 二进制通信协议规范](docs/protocol.md)
- [图标与 UI 规范（Material Symbols / 零 Emoji）](docs/icons-and-ui.md)
- [Windows 开发与运行指南](docs/dev-windows.md)
- [macOS 12.7 x86_64 专项适配指南](docs/dev-macos12-x86.md)
- [Android 构建与调试指南](docs/dev-android.md)
- [常见问题排查](docs/troubleshooting.md)

## 开源许可

本项目代码采用 [MIT License](LICENSE)；UI 图标采用 Google Material Symbols（Apache-2.0 License）。
