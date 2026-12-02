# ark-dimo-costruler

在 [`ZeroAd-06/ArknightsCostBarRuler`](https://github.com/ZeroAd-06/ArknightsCostBarRuler) 的基础上进行《明日方舟》危机合约（涤墨作战等高难极限帧操作）**印章费用尺**定制，采用「统一识别核心 + 可插拔捕获/配置适配层」架构，原生同时支持 **Android 模拟器分支** 与 **官方 PC 客户端分支**，并提供适用 **macOS** 的分发，同时兼容 `ArknightsCostBarRuler` 的本地 API v2 (`127.0.0.1:2606`) 与打轴 JSON 格式。

## 架构概览

```
  Emulator 分支 (MuMu 12 IPC / LDPlayer / ADB) ─┐
  PC 客户端分支 (DPI 窗口定位 + WGC/DXGI / BitBlt) ─┼─▶ CaptureBackend ─▶ 五级印章识别核心 (OrangeClock)
  Replay 分支 (合成信号 / 本地帧目录回放) ─────────┘                      ├─▶ PySide6 置顶 HUD 悬浮窗
                                                                       └─▶ ArknightsCostBarRuler API v2 (2606)
```

- **核心识别流水线 (`src/ark_costruler/core/`)**：
  1. **多候选前沿提取 (`frontend.py`)**：`FILL_GAP_TOL = 12` 桥接暗缝/白色游标、`SCAN_PAD = 2` 找回峰值边缘、右端锚定输出至多 4 个候选。
  2. **双段实测查找表 (`lut.py`)**：升段宁慢勿快取首帧 (`rise_oc`)，降段过采样贴近中心 (`fall_oc`)；非原生 1080p/2K 自动禁用印章主时钟并回退费用条。
  3. **方向状态机 (`direction.py`)**：`RISING -> ARMED -> FALLING -> RISING (cycle + 1)` 消除同像素宽升降歧义。
  4. **双闸单调求解 (`solver.py`)**：闸①轨迹方向一致（防详情页淡入收缩误判）、闸②物理流逝上界（暂停/降段收紧 `cap_tight`）、非暂停优先最小正 `Δ`（击毙静止伪源）、重锚需累计净推进 `CONFIRM_ADVANCE = 8`。
  5. **时钟决策层 (`clock.py`)**：单一真值 `latest_frame`，瞬时整帧遮挡冻结 (`ORANGE_FROZEN`)，绝不因单帧空白抖回费用条。
  6. **墙钟自助校准 (`calibration.py`)**：0.2x 慢放采满 2 周期 → 回绕切分 → 逐帧桶中位数 → 双周期交叉校验 → 热更新并落盘本机 LUT。

- **双平台捕获与配置**：
  - 模拟器配置：`configs/profiles/emulator_1440p.yaml`（推荐 2K）、`configs/profiles/emulator_1080p.yaml`
  - PC 客户端配置：`configs/profiles/pc_1440p.yaml`（推荐 2K，支持 `ui_scaler`）、`configs/profiles/pc_1080p.yaml`
  - 详细架构说明见 [docs/architecture.md](docs/architecture.md)。

- **`ArknightsCostBarRuler` 生态兼容 (`src/ark_costruler/compat/`)**：
  - 本地 HTTP API v2（`--api-port 2606`），输出 `apiVersion: 2`、`totalElapsedFrames`、`time (MM:SS:FF)`、`lapFrames`、`displayMode`、`cursorBlocked` 以及扩展字段 `sealClock`，并支持 `adjustTimer` / `setTimer` / `resetTimer` / `undoResetTimer` / `toggleLapTimer` 等指令。
  - 打轴 JSON 读写（`[{"frame": 450, "name": "Node@00:15:00", "color": "#ff6347"}]`）。

## 快速开始

```bash
# 1. 环境与后端自检（支持在 Linux 无额外二进制依赖直接运行核心与回放）
PYTHONPATH=src python3 -m ark_costruler doctor

# 2. 无头合成回放测试（可切换 emulator_1440p / pc_1440p）
PYTHONPATH=src python3 -m ark_costruler run --profile pc_1440p --backend replay --ticks 120

# 3. 启动 PySide6 置顶 HUD + 兼容 API v2（需安装 .[ui]）
pip install -e ".[cv,ui]"
ark-costruler run --profile pc_1440p --backend replay --ui --api-port 2606

# 4. 运行双周期自助校准（离线合成演示）
PYTHONPATH=src python3 -m ark_costruler calibrate --profile pc_1440p --backend replay --no-save

# 5. 运行单元测试（含 5 类遮挡边界、双周期校准与兼容协议）
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## Windows 真机接入后续步骤

1. **PC 官方端一键启动（内置 2560×1440 / 1920×1080 两套独立标准与 LUT）**：
   - 双击 `launch_pc_ruler.bat`（源码模式 `--profile auto` 自动识别 2K/1080p；独立发行包分别锁定 `pc_1440p` / `pc_1080p`，采用逐窗口 WinRT WGC GPU ROI 捕获并自动回退零拷贝 `PrintWindow` / `BitBlt`，附 2K 1D 光标宽度 `3px→4px` 次像素平台相位识别）。
   - 打包单文件 PC 可执行程序：`python scripts/build_pc_dist.py --profile pc_1440p`（产出 `dist/ark-dimo-costruler-pc-1440p.exe`）与 `python scripts/build_pc_dist.py --profile pc_1080p`（产出 `dist/ark-dimo-costruler-pc-1080p.exe`）。
   - 命令行校验 ROI：`PYTHONPATH=src python -m ark_costruler probe-roi --profile pc_1440p --backend wgc`。
   - 纯只读被动采样脚本：`python scripts/record_pc_trace.py --duration 95`。
2. **Emulator 模拟器端一键启动（推荐 MuMu 12 2560×1440）**：
   - 双击 `launch_mumu_ruler.bat` 或运行 `python scripts/build_emulator_dist.py --profile emulator_1440p`（产出 `dist/ark-dimo-costruler-emulator-1440p.exe`）。

## TODO（实机校验待办）

- [x] **PC 1440p（2560×1440）实机标定与核验**（`998.4 / 0.60 / 1000` 精确对齐、0/59 降段零误差、`20s00f` & `100s00f` 与模拟器完全一致、1D 光标 `3px→4px` 次像素识别与 100s 静态干扰抗 Flaky 实测通过）。
- [ ] **PC 1080p 实机跟帧与完整 2 圈被动采样核验**（`ark-dimo-costruler-pc-1080p.exe` + `python scripts/record_pc_trace.py --duration 95` 含可露希尔 `< 0` 1/8 速场景）。
