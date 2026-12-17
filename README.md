# vidpack

基于 FFmpeg 的视频批量压缩工具，用于长期归档：10-bit HEVC / AV1 输出，保留 HDR、色彩标签和拍摄元数据，按“拍摄时间_来源_类型”重命名，原文件绝不修改。

## 日常使用（不用打命令）

```
vidpack/
├─ input/            把要压缩的视频放这里（可以有子文件夹）
├─ output/           压缩结果、CSV 报告、续跑清单
├─ vidpack.cmd       双击：菜单（推荐）
├─ 压缩_GPU.cmd      快捷方式：直接处理 input/ → output/（NVIDIA 显卡，快）
├─ 压缩_CPU.cmd      快捷方式：同上，用 CPU（体积最小，很慢）
├─ 快速测试.cmd      快捷方式：同上，每个文件只压前 20 秒，先看效果
└─ app/              程序、配置和工具
```

1. 把视频放进 `input/`
2. 双击 `vidpack.cmd`，用 ↑↓ 选择、回车确认、Esc 返回上一级
3. 选“开始压缩”，先看预览（要压几个、跳过几个、每个文件的新名字、类型、编码器和质量值），确认后才开始
4. 跑完显示汇总：成功、跳过、失败，本次和累计节省了多少空间。然后可以打开输出文件夹、回主菜单或退出

### 菜单里能改的设置

| 设置 | 选项 |
|---|---|
| 编码方式 | GPU（NVIDIA NVENC）/ CPU |
| 编码格式 | HEVC / AV1（这台电脑用不了的会标成不可用） |
| 质量偏移 | −3 到 +3，越小越清晰、体积越大，旁边显示实际的 CQ / CRF 值 |
| 快速测试 | 关 / 只压前 20 秒 |
| 压完比原文件大时 | 保留并警告 / 丢弃 |
| 改了设置后已完成的文件 | 跳过 / 重压 |
| 输入、输出文件夹 | 默认 `input/` 和 `output/`，也可以输入别的路径 |

菜单会记住上次的选择（存在 `app/settings.local.json` 的 `menu` 里）。菜单只是外壳：每个选项都转成和命令行一样的参数，预览里会显示等效命令。

菜单需要一个 Python 包 [questionary](https://pypi.org/project/questionary/)，第一次用前装一次（没装时双击 `vidpack.cmd` 也会提示）：

```powershell
py -3 -m pip install -r app\requirements.txt
```

不想装的话，三个快捷方式 `.cmd` 不需要它：双击直接按默认设置处理 `input/` → `output/`，跑完停在窗口里显示汇总，按任意键关闭。

- 原视频**绝不修改、绝不删除**。`output/` 里的子文件夹结构和 `input/` 一样
- 可以随时再运行：已经压过的文件按 `output/vidpack_manifest.json` 跳过，只压新放进来的
- 也可以把任意文件夹**拖到**快捷方式 `.cmd` 上：结果放在那个文件夹旁边的 `<名>_vidpack`

## 依赖

- Python 3.10+（Windows 上用 `py -3`）
- [FFmpeg](https://ffmpeg.org/) 含 ffprobe。查找顺序：`app/settings.local.json` 的 `tools.ffmpeg_dir` → `app/tools/` 文件夹 → PATH
- [ExifTool](https://exiftool.org/)（可选，强烈建议）：放在 `app/tools/exiftool/exiftool.exe` 或 PATH。没有时跳过元数据补写，不会中断

核心引擎和命令行只用 Python 标准库；只有菜单（`vidpack.cmd`）需要 questionary（见 `app/requirements.txt`）。

## 设置文件（在 app/ 里）

- `settings.json`：通用默认值（默认输入 / 输出文件夹、文件名模板、设备代码、Log 识别规则等），随仓库提交
- `settings.local.json`：只属于你这台电脑的设置（例如 FFmpeg 路径），**不进 git**。复制 `settings.local.example.json` 改名后只写需要改的键，会覆盖 `settings.json` 里的同名值

## 命令行

在 `app/` 文件夹里运行：

```powershell
py -3 -m vidpack                                        # input/ → output/，GPU（NVENC HEVC）
py -3 -m vidpack "D:\Videos\2026"                       # 指定文件夹，输出到 D:\Videos\2026_vidpack
py -3 -m vidpack --test-seconds 20                      # 每个文件只压前 20 秒
py -3 -m vidpack --mode cpu                             # x265，体积最小但很慢
py -3 -m vidpack --codec av1                            # NVENC AV1（RTX 40 系及以后）
py -3 -m vidpack --dry-run                              # 只看文件名计划
py -3 -m vidpack --check                                # 检查工具和 GPU 编码器
py -3 -m vidpack.menu                                   # 菜单（和双击 vidpack.cmd 一样）
```

| 选项 | 说明 |
|---|---|
| `-o, --output` | 输出文件夹（默认：不写输入时是 `output/`，写了输入时是它旁边的 `<名>_vidpack`） |
| `--quality-offset N` | + 更小 / 质量更低，- 更大 / 质量更高 |
| `--discard-larger` | 压完不比原文件小就删除输出，并记录下来，下次不再压 |
| `--redo-changed` | 已完成的文件如果当时的编码设置不同，就重新压（默认跳过） |
| `--type LOG` | 强制所有文件的类型（识别不了的 Log 素材）；也可以在 `settings.json` 的 `type_rules` 里按文件夹指定 |
| `--keep-larger` | 压完比原文件大也保留（只警告），覆盖 `settings.json` 的默认值 |
| `--pause` | 结束后等按任意键再关闭窗口（`.cmd` 用） |

## 编码参数（app/presets.json）

| 预设 | 编码器 | 质量 |
|---|---|---|
| `hevc-gpu`（默认） | NVENC HEVC，p7 / tune hq / multipass fullres / lookahead 32 | CQ 29 |
| `av1-gpu` | NVENC AV1 | CQ 35 |
| `hevc-cpu` | x265 slow | CRF 26 |
| `av1-cpu` | SVT-AV1 preset 5 | CRF 38 |

全部输出 10-bit 4:2:0，GOP 2 秒，HEVC 用 `hvc1` 标签；4:2:2 / 4:4:4 素材质量值加成（HEVC/NVENC −1，SVT-AV1 −2）。参数只在 `presets.json` 里改。想找更好的参数，用独立的调优工具 [app/tools/tuning](app/tools/tuning/README.md)。

## 素材处理

- **SDR**（8/10-bit）：照常压，输出 10-bit
- **HLG / HDR10（PQ）**：保留 HDR，不做色调映射；色彩标签、母版显示元数据和 MaxCLL/MaxFALL 都带过去，压完用 ffprobe 检查，缺了会在日志里警告
- **杜比视界**：NVENC 保不住 RPU，按基础层（iPhone 是 HLG）保留，日志注明“杜比视界层已丢失”
- **Log**（F-Log / F-Log2 / Canon Log）：通过 ExifTool 标签识别，当普通 10-bit 压，不套 LUT
- **可变帧率**：`-fps_mode passthrough`，保持原始时间戳
- **旋转**：`-noautorotate`，保留原始方向标记，不改像素
- **音频**：AAC/MP3/AC3/EAC3/ALAC/Opus 直接复制，PCM 等转 AAC 320k；FFmpeg 处理不了的音轨（如 iPhone 空间音频 APAC）跳过并警告

## 元数据

- FFmpeg：`-map_metadata 0`；之后 ExifTool `-tagsFromFile 源 -all:all -overwrite_original`，并把相机标签映射进 XMP 和 QuickTime Keys（MP4 存不了 EXIF / 厂商私有标签）
- QuickTime Keys 只写一份：有 ExifTool 时由 ExifTool 写（标准位置 `moov/meta`）；没有 ExifTool 时由 FFmpeg `-movflags use_metadata_tags` 写（`settings.json` 的 `metadata.ffmpeg_metadata_tags`）
- 原文件名写进 comment；文件系统的创建 / 修改时间照搬
- 压完对比拍摄时间、GPS、品牌型号，有缺失或不一致就写进日志和 CSV

## 文件名

默认 `YYMMDD_HHMM_来源_类型.mp4`，例如 `261217_1430_IPH_HDR.mp4`。

- 时间：Apple `creationdate`（带时区）→ EXIF `DateTimeOriginal`（+`OffsetTimeOriginal`）→ `creation_time`（UTC 换算成本机时间）→ 文件修改时间
- 来源：`settings.json` 的 `devices` 映射成 3 个字母，识别不了用 `CAM`，完全没有信息用 `UNK`
- 类型：`SDR` / `HDR`（PQ）/ `HLG` / `DV` / `LOG`，`naming.omit_sdr` 可省略 SDR
- 同一分钟重名按拍摄时间加 `_2`、`_3`；模板在 `settings.json` 的 `naming` 里改

## 输出文件夹里有什么

- 压好的视频（子文件夹结构同输入）
- `vidpack_manifest.json`：断点续跑清单（源路径 + 大小 + 修改时间 → 输出）。按它判断“已完成”，不看文件名
- `vidpack_report_*.csv`：原路径、新文件名、来源设备、HDR 类型、编码器、大小、压缩率、耗时、状态、备注
- `vidpack_log_*.txt`

## 开发

```powershell
cd app
py -3 -m unittest discover tests
```

核心引擎（`app/vidpack/core`）和外壳（目前是命令行，以后加 PySide6 GUI）分开：引擎不打印任何东西，进度通过事件回调报告。

原版 PowerShell 脚本 `app/Compress-Videos.ps1`（`app/Run_*.cmd`）和未测试的 Python 改写版 `app/legacy/compress_videos.py` 保留作参考。

## 许可证

MIT
