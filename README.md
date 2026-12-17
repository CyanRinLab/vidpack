# vidpack

基于 FFmpeg 的视频批量压缩工具，用于长期归档：10-bit HEVC / AV1 输出，保留 HDR、色彩标签和拍摄元数据，原文件绝不修改。

> 状态：开发中。当前可用的是原版 PowerShell 脚本 `Compress-Videos.ps1`；Python 版（核心引擎 + CLI，以后加 PySide6 GUI）正在编写。

## 现有脚本（PowerShell）

把视频放进脚本所在文件夹，双击运行：

- `Run_GPU_Fast.cmd`：H.265，NVIDIA NVENC，速度快
- `Run_CPU_Smallest.cmd`：H.265，x265，体积最小但很慢

结果在 `Compressed` 子文件夹；已完成的文件会跳过，可以重复运行。

| 编码 | 编码器 | 质量值 |
|------|--------|--------|
| HEVC | CPU (x265) | CRF 26 |
| HEVC | GPU (NVENC) | CQ 29 |
| AV1 | CPU (SVT-AV1) | CRF 38 |
| AV1 | GPU (NVENC) | CQ 35 |

参数经过校准，目标约 VMAF 98。

## 依赖

- [FFmpeg](https://ffmpeg.org/)（含 ffprobe，需在 PATH 中）
- [ExifTool](https://exiftool.org/)（Python 版用于补回相机元数据，可选）

## 许可证

MIT
