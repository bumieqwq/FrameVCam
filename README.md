# VCam

将安卓手机摄像头通过局域网无线或 USB 有线转化为电脑虚拟摄像头与 OBS 采集源，并在电脑端通过**可调整裁剪框（ROI）**实时框选输出画面的跨平台工具。

> 当前版本：**`v0.8.0`** | 开源许可：**[GNU GPL-3.0](LICENSE)**

## 核心特性

- **低延迟混合传输（TCP 控制 + UDP 媒体）**：支持 `自动 / UDP / TCP` 切换与 UDP 连通性自动回落、AIMD 动态码率调节、实时链路延迟（ms）与丢包率（%）监控。
- **一键扫码 & 一键 USB 有线**：支持离线 ZXing 扫码连接、命名网卡切换，以及桌面端顶栏一键 **「USB 有线」**（多设备自动优先物理真机，`adb reverse` 低延迟稳定传输）。
- **实时可调裁剪框 & 跟随输入/输出双模式**：
  - **跟随输入**：100% 全选输入画面，自动同步输出分辨率与输出帧率（最高 240 FPS），支持手机横竖屏切换自动联动；
  - **跟随输出**：固定虚拟摄像头输出分辨率，选框居中最大化内切无黑边，同时支持 `16:9 / 9:16 / 4:3 / 1:1 / 自由` 比例与「同步选框分辨率」。
- **高帧率自适应支持（最高 4K@60 / 1080p@120~240 / 720p@120~240）**：动态探测镜头常规/高速帧率能力，支持高通 `StreamBasedFPSTable` 60 FPS 与逻辑多摄物理主摄自动升格、异常自动平滑降级不断流。
- **零冲突 OBS 直播/录制捕获**：内置后台本地拉流服务（`/cropped.mjpg`、`/view`、`/cropped.ts`、零重编码原画直通 `/raw.ts`）及按需开启的无边框纯净输出窗口（Clean Feed）。
- **专业手机端影院 HUD & 防抢占保活**：支持系统锁屏方向下的横竖屏 UI 旋转、圆弧对数变焦盘、高倍率可拖动陀螺仪小全览框、OLED 黑屏省电遮罩；摄像头被其他 App 抢占时不断连、电脑端展示动态待机测试图并支持点击恢复。
- **跨平台桌面端（Windows & macOS 12.7+ x86_64 Intel）**：零 OpenCV 依赖，全双端统一采用 [Material Symbols (Iconify)](https://icon-sets.iconify.design/material-symbols/) 矢量图标（零 Emoji）。

## 目录结构

```text
vcam/
├── .github/workflows/    # GitHub Actions CI/CD 自动测试、构建与 SLSA 溯源发布
├── assets/icons/         # Material Symbols 图标清单（单一真相源）
├── docs/                 # 架构、协议、平台开发与排障文档体系（私有仓完整保留）
├── scripts/              # 图标同步、ADB 有线脚本、公开镜像脱敏同步脚本
├── desktop/              # Python 桌面端（PySide6 + PyAV + NumPy + Pillow + pyvirtualcam）
└── android/              # 安卓端 App（Kotlin + Camera2 + MediaCodec + ZXing）
```

## 快速启动

### 1. 桌面端（Windows / macOS 12.7+ x86_64）

```powershell
# Windows (Python 3.12)
cd desktop
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-win.txt -e .
python -m vcam_desktop
```

macOS 12.7 Intel 请参考 [macOS 12.7 x86_64 专项适配指南](docs/dev-macos12-x86.md) 使用 Python 3.11 与 `requirements-mac12.txt`。

### 2. 安卓端 App

```powershell
cd android
.\gradlew.bat testDebugUnitTest assembleDebug
adb install -r app\build\outputs\apk\debug\app-debug.apk
```

### 3. 连接使用

1. 电脑端点击顶部 **「启动监听」**（无线）或直接点击 **「USB 有线」**（数据线模式），再点击右侧 **「开启虚拟摄像头」** 或 OBS **「后台拉流」**。
2. 手机端打开 **VCam**，扫码或填入 `IP:端口`（USB 有线填 `127.0.0.1:9000`）点击绿色播放按钮开始推流。
3. 在会议/直播软件中选择 `OBS Virtual Camera`（或将 OBS 拉流地址填入媒体源/浏览器源）。

## 开源许可

本项目采用 [GNU General Public License v3.0 (GPL-3.0)](LICENSE) 开源；UI 图标采用 Google Material Symbols（Apache-2.0 License）。
