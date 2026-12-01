# 系统架构与双分支设计文档

> 领域约束、可露希尔负费 1/8 速机制、第 10 秒 31 帧舍入规律及 PC 端实测参数详见 [domain-mechanics.md](domain-mechanics.md)。

## 1. 总体分层

项目严格分为四层，确保算法核心与操作系统/捕获方式完全解耦：

1. **捕获适配层 (`ark_costruler.capture`)**
   - `CaptureBackend` 统一输出原生游戏视口坐标系下的 `Frame(width, height, timestamp_s, pixels)`。
   - **Emulator 分支 (`capture/emulator/`)**：
     - `mumu.py`：MuMu 12 `external_renderer_ipc.dll` 高帧率直采骨架。
     - `ldplayer.py`：雷电模拟器快速捕获骨架。
     - `adb.py`：通用 `adb exec-out screencap -p` 慢速回退（用于跨平台对齐 ROI 与暂停态验证）。
   - **PC 分支 (`capture/pc/`)**：
     - `window.py`：Per-Monitor v2 DPI 感知 + 客户区矩形提取（剥离标题栏与窗口边框），记录官方 PC 客户端 `ui_scaler`（UI 比例缩放）。
     - `wgc.py`：Windows Graphics Capture / DXGI (`dxcam`) 高帧率客户区捕获。
     - `bitblt.py`：Win32 `PrintWindow(PW_RENDERFULLCONTENT)` / `BitBlt` 窗口模式回退。
   - **Replay 分支 (`capture/replay.py`)**：
     - `SyntheticSealReplayBackend`：支持 1200 帧完整周期与可编程遮挡注入器。
     - `DirectoryReplayBackend`：读取本地 PNG/JPG 帧序列做真机截图离线回归。

2. **统一识别核心 (`ark_costruler.core`)**
   - 五级流水线：`extract_candidates` → `SealBarLUT.lookup` → `DirectionStateMachine` → `MonotonicSolver.observe` → `OrangeClock.tick`。
   - 严禁依赖 Windows API、ADB 或 Qt，支持纯标准库无头回归测试。
   - 包含 5 类遮挡边界防护：
     - (a) 干员立绘左遮挡 → 右端锚定 + 冻结自愈
     - (b) 详情页淡入压缩 → 闸①方向一致 + 闸②物理上界
     - (c) 降段末端满盖突变 (`fill=0`) → 暂停/降段收紧上限 `cap_tight`
     - (d) 0.2x 技能就绪图标中段切断 → 多候选 + 最小正 `Δ`
     - (e) 静止特效伪源钉死 → 非暂停压低 `Δ=0` + 重锚净推进阈值 `CONFIRM_ADVANCE = 8`

3. **生态兼容层 (`ark_costruler.compat`)**
   - 对齐 `ZeroAd-06/ArknightsCostBarRuler` 的 `127.0.0.1:2606` 本地 API v2 协议，支持外部打轴器直接接入印章主时钟。
   - 兼容打轴文件 JSON 数组格式 (`frame`, `name`, `color`) 与 `MM:SS:FF`（30 FPS）时间码互转。

4. **HUD 表现层 (`ark_costruler.ui`)**
   - `OverlayViewModel` 为纯 Python 状态机，可无头测试。
   - `overlay.py` 提供 PySide6 无边框置顶透明悬浮窗，采用 `ArknightsCostBarRuler` 风格深色半透明面板（`MM:SS:FF` + 绝对帧 + 周期内帧 + `+lap` 分段计帧 + 悬停微调工具栏 + 右键缩放/模式菜单）。

## 2. 推荐开发与真机联调路线

1. **阶段 A（当前已完成）**：完成双分支统一框架、五级流水线核心、双周期自助校准、API v2 兼容层、PySide6 HUD 骨架与离线合成单元测试。
2. **阶段 B（Windows 实机 ROI 标定）**：分别采集官方 PC 客户端 2K/1080p 与 MuMu 12 2K/1080p 实战截图放入回放目录，用 `dir_replay` 精确校准 `seal_bar_roi`、`cost_bar_roi`、`pause_indicator_roi` 和 PC `ui_scaler` 映射表。
3. **阶段 C（真机高帧率捕获补全）**：在 Windows 实机上联调 `mumu.py` 的 `nemu_connect/nemu_capture_display`、`wgc.py` 的 `dxcam`/WinRT WGC 与 `pc_cursor_guard` 光标遮挡检测，以及 WebSocket 实时推送升级。
