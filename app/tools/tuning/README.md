# 参数调优工具（app/tools/tuning）

独立工具，主程序不会调用它，它也**不会修改** `presets.json`：只读取里面的当前参数作为基线，最后打印建议片段，由你决定要不要手动换上。

VMAF 计算和二分搜索与主程序的“自动寻找 CQ”共用同一份代码（`app/vidpack/core/quality.py`）。主程序按视频自动选 CQ；这个工具用来研究参数组合（AQ、B 帧、GOP 等）和整体基线。

需要带 libvmaf 的 FFmpeg（例如 gyan.dev 的 full 版）。FFmpeg 的查找顺序：`--ffmpeg-dir` → `settings.local.json` / `settings.json` 的 `tools.ffmpeg_dir` → `app/tools/` 文件夹 → PATH。

> VMAF 对 HDR（PQ/HLG）不准，请用 **SDR** 样片。HDR 样片会给出警告，结果里也会注明。

## 1. 准备样片（2～3 个，每个 15～20 秒）

```powershell
py -3 app/tools/tuning/tune.py prepare "D:\素材\clip.mp4" --start 10 --duration 20 --name canon_city
```

样片直接复制流（不重新编码），保存到 `app/tools/tuning/samples/`（已被 git 忽略）。

## 2. 搜索质量值

```powershell
py -3 app/tools/tuning/tune.py search --encoder hevc_nvenc
py -3 app/tools/tuning/tune.py search --encoder libx265 --target-mean 96 --target-low 92
```

用二分法找出**每个样片**都满足“VMAF 平均 ≥ 95 且 1% 最低帧 ≥ 90”的最大压缩值（NVENC 的 `-cq`、CPU 的 `-crf`），同时记录体积和速度。“1% 最低帧”是逐帧 VMAF 分数的第 1 百分位。

## 3. 对比参数组合

```powershell
py -3 app/tools/tuning/tune.py compare --encoder hevc_nvenc --q 29
py -3 app/tools/tuning/tune.py compare --variants baseline,spatial-aq,bf4-middle,gop-4s
py -3 app/tools/tuning/tune.py list      # 所有编码器和组合
```

输出一张表：体积、相对基线的变化、VMAF、1% 最低、速度。显卡不支持的参数会先用很短的测试编码检查，不支持就跳过并注明原因。

## 常用选项

| 选项 | 说明 |
|---|---|
| `--samples a.mp4 b.mp4` | 指定样片（默认 `samples/` 里全部） |
| `--max-seconds 5` | 每个样片只用前 N 秒（快速试跑） |
| `--model vmaf_4k_v0.6.1` | VMAF 模型（默认 `vmaf_v0.6.1`） |
| `--range 24 34` | search 的搜索范围 |

## 结果

保存到 `app/tools/tuning/results/日期_显卡型号.json` 和同名 `.csv`（同一天再跑会加上时间）。这个文件夹已被 git 忽略。

## 以后加 Intel / AMD

在 `tune.py` 的 `ENCODERS` 里加一项，写上自己的 `base` 参数和质量参数名（如 QSV 的 `-global_quality`），`family` 用来决定哪些对比组合适用。
