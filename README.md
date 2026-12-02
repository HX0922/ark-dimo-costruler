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

1. **PC 官方端一键启动（自动适配 2560×1440 / 1920×1080）**：
   - 双击 `launch_pc_ruler.bat`（默认 `--profile auto` 自动识别 2K/1080p 悬浮窗 + API v2 `2606`，纯标准库 Tkinter + `ctypes` 零拷贝 `CreateDIBSection` ~59 Hz 零额外依赖；也可显式传 `--profile pc_1440p` 或 `--profile pc_1080p`）。
   - 命令行校验 2K/1080p ROI：`PYTHONPATH=src python -m ark_costruler probe-roi --profile pc_1440p --backend bitblt`。
   - 纯只读被动采样脚本：`python scripts/record_pc_trace.py --duration 95`。
   - 打包单文件 PC 可执行程序：`python scripts/build_pc_dist.py`（产出 `dist/ark-dimo-costruler-pc.exe`）。
2. **Emulator 模拟器端一键启动（推荐 MuMu 12 2560×1440）**：
   - 双击 `launch_mumu_ruler.bat` 或运行 `python scripts/build_emulator_dist.py`（产出 `dist/ark-dimo-costruler-emulator.exe`）。

## TODO（实机校验待办）

- [ ] **PC 1080p 实机跟帧与完整 2 圈被动采样核验**（`launch_pc_ruler.bat` + `python scripts/record_pc_trace.py --duration 95` 含可露希尔 `< 0` 1/8 速场景）。
- [ ] **PC 1440p（2560×1440）异机实机 `probe-roi` 与 `998.4 px` vs `1000.0 px` 精确对齐**（核验后回填 `configs/profiles/pc_1440p.yaml` 并生成内置 LUT）。
