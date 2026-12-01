# ark-dimo-costruler 开发约定

## 项目定位

复刻《明日方舟》危机合约（涤墨作战等高难极限帧操作）**印章费用尺**基础设施，采用「统一识别核心 + 可插拔捕获/配置适配层」架构，同时支持：
- **Emulator 分支**：Android 模拟器（MuMu 12 IPC / 雷电 LDPlayer / 通用 ADB 回退）
- **PC 分支**：《明日方舟》官方 PC 客户端（Windows Graphics Capture / DXGI / Win32 PrintWindow & BitBlt）
- **Replay 模式**：合成信号与本地录屏/帧序列回放（用于 Linux/Windows 离线算法回归与 UI 调试）

## 目录边界

- `src/ark_costruler/core/`：平台无关的算法核心（五级流水线、费用条回退、自助校准、运行引擎）。严禁在此目录引入 Windows API、ADB 或 Qt 依赖。
- `src/ark_costruler/capture/emulator/`：模拟器捕获后端实现与设备枚举。
- `src/ark_costruler/capture/pc/`：PC 客户端窗口定位、DPI 适配与捕获后端实现。
- `src/ark_costruler/ui/`：悬浮窗 ViewModel（纯 Python，可无头测试）与 PySide6 置顶透明窗口。
- `configs/profiles/`：按平台与原生分辨率划分的 ROI 与标定配置；非原生分辨率默认禁用印章主时钟并退回费用条。

## 测试与质量

- 算法改动必须补充单元测试（重点覆盖 5 类遮挡边界、量化边界、双周期自助校准）。
- 核心测试需保持在仅安装 Python 3.12 标准库（及可选 `PyYAML`）的环境中可通过 `PYTHONPATH=src python3 -m unittest discover -s tests -v` 直接运行。
