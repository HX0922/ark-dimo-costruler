# 查找表（LUT）说明

本目录用于存放导出的基准查找表，本机自助校准结果默认写入 `data/local_luts/<profile>.json`（已被 `.gitignore` 忽略）。

## JSON 结构

```json
{
  "version": 1,
  "profile": "pc_1440p",
  "native_width": 2560,
  "native_height": 1440,
  "full_px": 1108,
  "period_frames": 1200,
  "entry_offset": 541,
  "rise_oc": [0, 1, 2, "... 长度 = full_px + 1"],
  "fall_oc": [1199, 1198, "... 长度 = full_px + 1"],
  "calibrated": true,
  "created_at": "2026-12-01T00:00:00Z"
}
```

## 标定原则

1. **升段 (`rise_oc`)**：宁慢勿快、绝不超报——同一像素宽首次出现的最小周期内帧 `oc`。
2. **降段 (`fall_oc`)**：过采样区（约 14~19 px/帧）——每个像素贴靠最近的标定帧。
3. **本机自助校准**：在「战斗内 + 暂停 + 0.2x 慢放」状态下执行 `ark-costruler calibrate`，以约 30ms 间隔采满 2 个完整周期，通过墙钟时间戳按桶取中位数并双周期交叉校验后自动覆盖落盘。
