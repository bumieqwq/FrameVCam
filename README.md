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

## 快速启动

### 1. 启动桌面端（Windows / macOS 12.7 x86_64）

```powershell
# Windows (Python 3.12)
cd desktop
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-win.txt -e .
python -m vcam_desktop
```

macOS 12.7 Intel 老机请按 [macOS 12.7 x86_64 专项适配指南](docs/dev-macos12-x86.md) 使用 `Python 3.11` 与 `requirements-mac12.txt` 安装并初始化 OBS DAL 插件。

### 2. 编译并安装安卓端 App

```powershell
cd android
.\gradlew.bat testDebugUnitTest assembleDebug
adb install -r app\build\outputs\apk\debug\app-debug.apk
```

### 3. 连接使用

1. 电脑端点击顶部 **“启动监听”**，点击 **“开启虚拟摄像头”**。
2. 手机端打开 **VCam**，点击扫码按钮扫描电脑端 **“扫码连接”** 二维码（或手动输入电脑显示的 `IP:端口`）即可无线推流。
3. 在电脑端直接拖动或缩放蓝色裁剪框，虚拟摄像头将实时输出框选画面（微信/腾讯会议/Zoom/浏览器选择 `OBS Virtual Camera`）。
4. 若 Wi-Fi 存在 AP 隔离，可插 USB 线运行 `python scripts/adb_usb_fallback.py --port 9000`，手机端填 `127.0.0.1:9000` 即可走有线应急。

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
