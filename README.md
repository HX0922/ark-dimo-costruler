# ark-dimo-costruler

[![Version](https://img.shields.io/badge/version-v0.3.1-blue.svg)](https://github.com/HX0922/ark-dimo-costruler/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](pyproject.toml)

《明日方舟》危机合约（涤墨作战等高难极限帧操作）**印章费用尺**（*Arknights DiMo Cost Ruler*）。

本项目基于 [`ZeroAd-06/ArknightsCostBarRuler`](https://github.com/ZeroAd-06/ArknightsCostBarRuler) 生态与 `philimao` 印章条识别技术方案重构，采用「**统一五级识别核心 + 可插拔捕获/配置适配层**」架构：以顶部**红/橙色印章进度条**为主时钟、右下角**白色费用回复条**为次级辅助与非原生分辨率回退源，在**可露希尔负费 1/8 速回费、0.2x 慢放选人、立绘/技能图标遮挡、暂停帧步进**等极端场景下实现稳定、单调的逐逻辑帧（`1/30 s`）读数。

---

## 核心特性

- **PC 统一自动适配（v0.3.0）**：单个 PC 发行包自动识别游戏客户端分辨率（`2560×1440` / `1920×1080`）与游戏内 UI 缩放（**90% 默认 / 100% 满格**），内置 4 套实机校准零误差 LUT；遇到异形屏或非原生分辨率时给出实时设置引导。
- **双平台零依赖高帧率捕获**：
  - **官方 PC 客户端（Windows）**：纯 `ctypes` 逐窗口 **WinRT WGC GPU ROI**、**DXGI GPU ROI** 及零拷贝 RAII `CreateDIBSection`（`PrintWindow`）三级捕获，可穿透透明置顶 HUD 直接抓帧，窗口重启自动重连。
  - **Android 模拟器（Windows）**：原生支持 **MuMu 12 IPC DLL**（v4/v5 及方舟定制版自动发现，90 Hz 级别）、雷电 LDPlayer、MAA / 通用 ADB 回退。
  - **macOS 原生高速捕获（macOS 12.3+）**：内置轻量 Objective-C **ScreenCaptureKit** 动态库（`libark_sck.dylib`，纯 `ctypes` 调用），支持 60–120 FPS 逐窗口无损 BGRA 捕获、穿透上方悬浮窗与窗口标题栏自动裁切，通吃 MuMuPlayer Pro / PlayCover 等窗口。
  - **离线 Replay**：合成信号与本地帧序列目录回放（支持 macOS / Linux / Windows 算法回归与调试）。
- **抗遮挡五级识别核心 + 次像素相位增强**：
  - 覆盖原报告全部 5 类实战遮挡（左端立绘遮挡、详情页淡入收缩、降段末端满盖、中段技能就绪图标切断、静止特效伪源）及 100s 长战静态干扰抗 Flaky 保护；
  - 2K 分辨率启用零开销 1D 光标宽度（`3px → 4px`）次像素平台相位检测；
  - 内置《明日方舟》**第 10 秒 31 帧**游戏内时间码规则与 2 周期墙钟自助校准。
- **开箱即用的置顶悬浮窗 HUD**：纯标准库 Tkinter 零依赖构建（亦可选 PySide6），支持无边框置顶、鼠标穿透、系统托盘、全局热键、窗口吸附跟随、Flaky 状态告警、Lap 分段计时与打轴节点提示。
- **生态完全兼容**：原生提供与 `ArknightsCostBarRuler` 兼容的本地 HTTP **API v2**（默认 `127.0.0.1:2606`）与打轴 JSON 格式，另附 `/debug/probe`、`/debug/trace`、`/debug/cursor_burst` 诊断端点。

---

## 快速使用（Release 预编译包）

前往 [GitHub Releases](https://github.com/HX0922/ark-dimo-costruler/releases) 下载对应平台产物（均附 `SHA256SUMS.txt`）：

| 产物文件名 | 适用平台 | 说明 |
| --- | --- | --- |
| `ark-dimo-costruler-pc.exe` | Windows x64（官方 PC 端） | **PC 统一版**：自动识别 `2560×1440` / `1920×1080` 及 90% / 100% UI 缩放，内置 WGC / BitBlt 捕获与全部 4 套校准 LUT |
| `ark-dimo-costruler-emulator-1440p.exe` | Windows x64（MuMu 12 模拟器） | **模拟器 2K 版**：自动发现 MuMu 12 IPC，默认 `emulator_1440p`（亦可通过参数切换 `emulator_1080p`） |
| `ark-dimo-costruler-pc-macos.zip` | macOS arm64 (12.3+) | PC/PlayCover 版 `.app` 打包（内置 `libark_sck.dylib` 原生 ScreenCaptureKit 逐窗口捕获，首次需授予录屏权限） |
| `ark-dimo-costruler-emulator-1440p-macos.zip` | macOS arm64 (12.3+) | 模拟器 2K 版 `.app` 打包（内置 `libark_sck.dylib` 原生 ScreenCaptureKit 捕获 MuMuPlayer Pro，无 dylib 时回退 ADB） |

### 推荐游戏分辨率与 UI 设置

- **标准 16:9 显示器（`2560×1440` 或 `1920×1080`）**：推荐将《明日方舟》PC 端设为**无边框全屏**，游戏内 UI 缩放保持默认（90%）或拉满（100%）均可自动识别。
- **非 16:9 异形屏 / 超宽屏 / 16:10 笔记本屏**：推荐将游戏窗口化设为 **`1920×1080`**（若显示器高度允许，亦可窗口化设为 `2560×1440`）。
- **MuMu 12 模拟器**：推荐在模拟器设置中将分辨率设为 **`2560×1440`（2K）**以获得最高帧分辨精度。
- **非原生分辨率说明**：当捕获画面非原生 `2560×1440` 或 `1920×1080` 时，系统会自动禁用印章主时钟并回退至右下角费用白条，绝不做低清插值误导读数。

### 悬浮窗全局快捷键（Windows）

| 快捷键 | 功能 |
| --- | --- |
| `Ctrl + Alt + H` | 显示 HUD / 重置窗口到屏幕可见区域 |
| `Ctrl + Alt + T` | 切换鼠标穿透（Click-Through） |
| `Ctrl + Alt + L` | 开启 / 关闭分段计时（Lap） |
| `Ctrl + Alt + R` | 重置当前计时归零（支持撤销） |
| `Ctrl + Alt + Z` | 撤销上一次计时归零 |
| `Ctrl + Alt + ←` / `→` | 手动微调当前读数 `-1` / `+1` 帧 |

> 右键悬浮窗或系统托盘图标可切换显示模式、透明度、缩放比例、窗口跟随吸附、加载打轴 JSON 及触发 2 周期本机自助校准。

---

## 架构概览

```text
  Emulator 分支 (MuMu 12 IPC / LDPlayer / MAA / ADB) ──┐
  PC 客户端分支 (DPI 定位 + WinRT WGC / DXGI / BitBlt) ─┼─▶ CaptureBackend ─▶ 五级印章识别核心 (OrangeClock)
  Replay 分支 (合成信号 / 本地帧目录回放) ──────────────┘                      ├─▶ Tkinter / PySide6 置顶 HUD
                                                                               └─▶ Compat API v2 (:2606) + /debug/*
```

### 核心识别流水线（`src/ark_costruler/core/`）

1. **多候选前沿提取（`frontend.py`）**：`FILL_GAP_TOL = 12` 桥接暗缝/白色游标、`SCAN_PAD = 2` 找回峰值边缘、右端锚定输出至多 4 个候选。
2. **双段实测查找表（`lut.py`）**：升段保守取首帧（`rise_oc`），降段过采样贴近中心（`fall_oc`）；支持「本机校准 > 内置实测 > 标称模型」三级自动加载。
3. **方向状态机（`direction.py`）**：`RISING → ARMED → FALLING → RISING (cycle + 1)` 消除升降同像素宽歧义。
4. **双闸单调求解（`solver.py`）**：闸①轨迹方向一致（拦截详情页淡入收缩）、闸②物理流逝上界（含墙钟物理上界防跳周期，暂停/降段收紧 `cap_tight`）、非暂停优先最小正 `Δ`（拦截静止伪源）、失步重锚需累计净推进 `CONFIRM_ADVANCE = 8`。
5. **主时钟与次像素融合（`clock.py` / `subpixel.py` / `costbar.py`）**：单一真值 `latest_frame`，结合 2K 1D 光标宽度次像素相位与费用白条在线速率学习，瞬时全遮挡冻结或平滑桥接后由主印章条自愈纠偏。
6. **墙钟自助校准（`calibration.py`）**：0.2x 慢放采满 2 周期 → 回绕切分 → 逐帧桶中位数 → 双周期交叉校验 → 热更新并落盘本机 LUT。

### 实测配置与标定参数一览

| Profile | 平台与分辨率 | UI 缩放 | 印章条模型（`bar_width / offset / full_px`） | 内置校准 LUT |
| --- | --- | --- | --- | --- |
| `pc_1440p` | PC `2560×1440` | 90%（默认） | `998.4 / 0.60 / 1000` | `configs/lut/pc_1440p.json` |
| `pc_1440p`（`alt_ui_scale`） | PC `2560×1440` | 100% | `1109.333333 / 2.0 / 1109` | `configs/lut/pc_1440p_ui100.json` |
| `pc_1080p` | PC `1920×1080` | 90%（默认） | `748.8 / 0.95 / 750` | `configs/lut/pc_1080p.json` |
| `pc_1080p`（`alt_ui_scale`） | PC `1920×1080` | 100% | `832.0 / 1.5 / 832` | `configs/lut/pc_1080p_ui100.json` |
| `emulator_1440p` | MuMu 12 `2560×1440` | 100% | `1109.333333 / 2.0 / 1109` | 标称零误差模型 |
| `emulator_1080p` | 模拟器 `1920×1080` | 100% | `832.0 / 1.5 / 832` | 标称模型 |

详细架构设计与游戏底层领域机制（可露希尔 1/8 速回费、第 10 秒 31 帧舍入、镜头偏移与 5 类遮挡边界）见：
- [docs/architecture.md](docs/architecture.md)
- [docs/domain-mechanics.md](docs/domain-mechanics.md)

---

## 源码运行与开发指南

要求 **Python 3.12+**，核心与内置 Tkinter 悬浮窗仅需 `PyYAML`（可选安装 `numpy`、`pillow`、`pystray` 以获得完整体验与托盘支持）。

### 1. Windows 一键启动脚本

```bat
:: 官方 PC 客户端（默认 --profile auto，自动识别 1440p/1080p 与 90%/100% UI 缩放）
launch_pc_ruler.bat
launch_pc_ruler.bat --console
launch_pc_ruler.bat --profile pc_1080p

:: MuMu 12 模拟器（自动识别 2K/1080p）
launch_mumu_ruler.bat
```

### 2. CLI 常用命令

```bash
# 环境、配置与后端自检
PYTHONPATH=src python -m ark_costruler doctor

# 发现当前运行的模拟器实例与 PC 客户端窗口
PYTHONPATH=src python -m ark_costruler list-targets

# 启动 PC / MuMu 置顶悬浮窗（默认开启 API v2 2606 端口）
PYTHONPATH=src python -m ark_costruler pc-hud --profile auto --backend auto --api-port 2606
PYTHONPATH=src python -m ark_costruler mumu-hud --profile auto --api-port 2606

# 单帧实机 ROI 对齐探针
PYTHONPATH=src python -m ark_costruler probe-roi --profile pc_1440p --backend wgc

# 离线合成回放 / 双周期自助校准（支持 --from-trace 离线轨迹校准）
PYTHONPATH=src python -m ark_costruler run --profile pc_1440p --backend replay --ticks 120
PYTHONPATH=src python -m ark_costruler calibrate --profile pc_1080p --backend replay --no-save

# 纯只读被动录制实机轨迹（零键鼠注入，输出可直接喂给 calibrate --from-trace）
python scripts/record_pc_trace.py --duration 95
```

### 3. 本地打包独立发行版

```bash
pip install pyinstaller numpy pillow pystray PyYAML

# 打包统一 PC 版 -> dist/ark-dimo-costruler-pc.exe（macOS 下为 .app + -macos.zip）
python scripts/build_pc_dist.py --profile auto

# 打包模拟器 2K 版 -> dist/ark-dimo-costruler-emulator-1440p.exe
python scripts/build_emulator_dist.py --profile emulator_1440p
```

### 4. 运行单元测试

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

---

## API v2 与打轴生态兼容

启动 HUD 时默认在 `http://127.0.0.1:2606/` 监听本地 HTTP 服务（可通过 `--api-port 0` 关闭）：

- **`GET /`**：返回 `ArknightsCostBarRuler` API v2 快照（`apiVersion: 2`、`totalElapsedFrames`、`time`、`lapFrames`、`displayMode`、`cursorBlocked` 及扩展 `sealClock` 字段）。
- **`POST /`**：接收 JSON 指令，支持 `adjustTimer`、`setTimer`、`resetTimer`、`undoResetTimer`、`toggleLapTimer`、`setDisplayMode` 等。
- **内置诊断端点**：
  - `GET /debug/probe`：当前实时帧 ROI 像素与主时钟状态探针；
  - `GET /debug/trace?changes_only=1&limit=2000`：获取近期运行轨迹缓冲；
  - `GET /debug/cursor_burst?n=55`：高频抓取光标前沿宽度用于次像素调参。
- **打轴 JSON 格式**：与上游打轴工具一致，例如：
  ```json
  [
    {"frame": 450, "name": "Node@00:15:00", "color": "#ff6347"},
    {"frame": 900, "name": "Deploy Myrtle", "color": "#32cd32"}
  ]
  ```

---

## 目录结构

```text
├── configs/
│   ├── profiles/        # emulator_{1080p,1440p}.yaml、pc_{1080p,1440p}.yaml
│   └── lut/             # 内置实测校准 LUT（PC 1080p/1440p × 90%/100% UI）
├── docs/                # 架构设计（architecture.md）与游戏领域机制（domain-mechanics.md）
├── scripts/             # 启动器、PyInstaller 打包脚本、只读轨迹录制脚本
├── src/ark_costruler/
│   ├── core/            # 平台无关五级识别核心、次像素检测、自助校准与运行引擎
│   ├── capture/         # emulator（MuMu/LDPlayer/MAA/ADB）、pc（WGC/DXGI/BitBlt）、replay
│   ├── compat/          # ArknightsCostBarRuler API v2 与打轴 JSON 兼容层
│   └── ui/              # OverlayViewModel、零依赖 Tkinter HUD、可选 PySide6 HUD
└── tests/               # 核心算法、遮挡边界、双周期校准、捕获后端与 HUD 单元测试
```

---

## 致谢与开源协议

- 感谢 [`ZeroAd-06/ArknightsCostBarRuler`](https://github.com/ZeroAd-06/ArknightsCostBarRuler)（`Copyright (c) 2025 Z_06`）提供的费用条尺子生态、API v2 协议、打轴 JSON 规范与交互设计灵感。
- 感谢 `philimao` 发布的《明日方舟》印章费用尺识别技术报告与遮挡边界分析。

本项目继承上游采用 **[MIT License](LICENSE)** 开源，保留原始版权声明 `Copyright (c) 2025 Z_06` 及本项目衍生修改版权声明 `Copyright (c) 2026 HX0922`。
