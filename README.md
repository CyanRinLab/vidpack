# vidpack

基于 FFmpeg 的视频批量压缩工具，用于长期归档：10-bit HEVC / AV1 输出，保留 HDR、色彩标签和拍摄元数据，按“拍摄时间_来源_类型”重命名，原文件绝不修改。

## 日常使用（不用打命令）

```
vidpack/
├─ input/            把要压缩的视频放这里（可以有子文件夹）
├─ output/           压缩结果和续跑清单
├─ logs/             所有处理记录（运行后自动建立，不进 git）
├─ vidpack-gui.cmd   双击打开窗口（图形界面）
├─ vidpack.cmd       双击打开终端菜单（命令行界面）
└─ app/              程序、配置和工具
```

1. 把视频放进 `input/`
2. 双击 `vidpack-gui.cmd` 打开窗口（也可以把文件夹从资源管理器拖进窗口来设输入 / 输出文件夹），或者双击 `vidpack.cmd` 用终端菜单。两个入口功能相同、共用同一份设置
3. 选一种开始方式，先看预览（要压几个、跳过几个、每个文件的新名字、类型、编码器和实际 CQ），确认后才开始
4. 压缩时显示每个文件和全部的进度、日志，随时可以停止（自动寻找 CQ 的试编码阶段也能立即停）
5. 跑完显示汇总：成功、跳过、失败，每个文件实际用的 CQ，本次和累计节省了多少空间，可以直接打开输出文件夹

窗口和终端菜单是同一套功能、同一份设置，结构如下（窗口里是左侧的“开始 / 定制 / 素材统计 / 处理记录”）。终端菜单用 ↑↓ 选择、回车确认、Esc 返回上一级：

```
vidpack
├─ ▶ 快速开始            默认设置（GPU HEVC、预设 CQ，不开 AQ 和自动寻找）
├─ ▶ 按上次设置开始      用“定制”里保存的设置
├─ 快速测试              按上次设置，每个文件只压前 20 秒，固定用预设参数（AQ 和自动寻找不用）
├─ 预测 CQ（不压缩）     只找出每个视频该用的 CQ、估算压完多大；可开“精确预测”“重新预测”
├─ 定制                  顶部显示当前设置摘要
│   ├─ ▶ 开始压缩
│   ├─ 编码方式 / 编码格式
│   ├─ 质量              基准 29，偏移 +0 → 实际 29（自动寻找时不用）
│   ├─ 自适应量化 AQ
│   ├─ 自动寻找 CQ ▸      开关、画质目标、长度阈值、搜索范围、整片校验和它的门槛
│   ├─ 高级 ▸             压完更大时、源已高效时、已完成的文件、输入 / 输出文件夹
│   ├─ 恢复默认
│   └─ 返回
├─ 查看各类素材统计      按素材类别统计样本数、平均最佳 CQ、平均压缩率；只给建议，不改 presets.json
├─ 处理记录              最近 30 条记录，可以只看压缩或只看预测
└─ 退出
```

### 定制里的设置

| 分组 | 设置 | 选项 |
|---|---|---|
| 编码 | 编码方式 | GPU（NVIDIA NVENC）/ CPU |
| 编码 | 编码格式 | HEVC / AV1（这台电脑用不了的会标成不可用） |
| 质量 | 质量 | 偏移 −3 到 +3，旁边显示“基准 CQ 29，偏移 +0 → 实际 CQ 29（4:2:2 素材 28）”，随编码方式、格式变化；自动寻找时不用 |
| 质量 | 自适应量化 AQ | GPU：关 / 开（NVENC spatial + temporal AQ）；CPU：默认 / 加强（x265 `aq-mode=3`，SVT-AV1 `enable-variance-boost=1`）。默认关 / 默认；不支持时自动去掉并提示 |
| 自动寻找 | 开关、VMAF 平均目标、第 5 百分位目标、长度阈值、搜索范围、整片校验（长度门槛、低分帧、低分帧占比） | 见下文。默认关 |
| 高级 | 压完比原文件大时 | **复制原片**（默认，把原片原样放进输出，扩展名不变）/ 保留并警告 / 丢弃（记下来以后不再压） |
| 高级 | 源已高效时 | **复制原片**（默认）/ 照常压缩，见下文 |
| 高级 | 改了设置后已完成的文件 | 跳过 / 重压 |
| 高级 | 输入、输出文件夹 | 默认 `input/` 和 `output/`，也可以输入别的路径 |

窗口和菜单会记住上次的选择（存在 `app/settings.local.json` 的 `menu` 里，两边共用）。它们只是外壳：每个选项都转成和命令行一样的参数，预览里会显示等效命令。

窗口需要 Python 包 [pywebview](https://pywebview.flowrl.com/)（用 Windows 自带的 Edge WebView2 显示，Windows 11 已内置），终端菜单需要 [questionary](https://pypi.org/project/questionary/)。第一次用前装一次：

```powershell
py -3 -m pip install -r app\requirements.txt
```

只装 questionary 就只能用 `vidpack.cmd`，只装 pywebview 就只能用 `vidpack-gui.cmd`。两个都不想装的话，可以在 `app` 文件夹里直接用下面的命令行，它只用 Python 标准库。窗口只加载程序自带的本地页面，不联网。

- 原视频**绝不修改、绝不删除**。`output/` 里的子文件夹结构和 `input/` 一样
- 可以随时再运行：已经压过的文件按 `output/vidpack_manifest.json` 跳过，只压新放进来的
- 输入文件夹可以在菜单里换成任意路径：不指定输出时，结果放在它旁边的 `<名>_vidpack`

### 源已高效的文件直接复制

源文件已经是 HEVC 或 AV1，并且 bpp（视频平均码率 ÷ 宽 ÷ 高 ÷ 帧率）低于阈值时，重压省不了多少还会损失画质，所以**直接复制原片**（扩展名不变），记录里注明“源已高效，未重压”。默认阈值 HEVC 0.05、AV1 0.04，在 `settings.json` 的 `skip_efficient` 里改；菜单“高级 → 源已高效时”或 `--efficient encode` 可以关掉。每条记录都有“源bpp”一列，方便以后校准阈值。快速测试只提示，照常压缩。

### 自动寻找 CQ

关闭时（默认）直接用 `presets.json` 的预设 CQ。开启后，每个视频按画质目标找出“刚好达标的最大 CQ”：

- **目标**：每一段样片都要 VMAF 平均 ≥ 93，且第 5 百分位帧 ≥ 90（可改）。不把各段合在一起平均：只要有一段不达标，这个 CQ 就不算通过
- **样片**：5 段，每段 4 秒，互不重叠：3 段均匀分布（全片三等分的中点），最复杂的一段（源码率最高），最暗最平滑的一段（关键帧缩小后测亮度、边缘细节和运动，亮度权重是细节和运动的 3 倍；避开片头片尾 2 秒、纯黑画面和最复杂那一段）。视频太短、切不出 5 段时用整片当唯一的样片，选中那一档的试编码直接作为最终视频，不再重压
- **长度阈值**：默认 0，所有长度都寻找（可改）；**HDR（HLG / PQ / 杜比视界）不寻找**，直接用预设，记录里注明“HDR 跳过”
- **搜索范围**：预设 −5 ～ +7（HEVC GPU 是 CQ 24～36，可改）
- **做法**：用和正式编码完全相同的参数试编码，二分法从中间档开始，直到“这一档达标、高一档不达标”都实际测过才停（24～36 最多 4 次），每一档都真的编码并测 VMAF，不靠插值猜。范围内都达不到目标时用范围下限，标“未达标”，记录里写上试过最好的 VMAF。同类素材已有 5 条以上同样目标的记录、选中的 CQ 相差不超过 4 档时，先在历史中位数 ±2 里找，碰到边界再扩到整个范围
- **记录**：每一档、每一段的 VMAF；是哪一段卡住了更高的 CQ（例如“CQ 31 最暗 第5百分位 89.20”）；样片里 VMAF 最低的 3 帧在原片里的时间。最低帧低于 85 时标“需肉眼检查”，并在 `logs/compare/<输出文件名>/` 生成那几帧的左右对比截图。只是提示，不影响选择
- **整片校验**（默认开，只对 ≥ 60 秒、切成 5 段样片的视频）：压完后逐帧测整片 VMAF。任意 1 秒内 VMAF 低于 87 的帧占到 30% 以上（三个值都可改），就把那里最差的 1 秒前后共 4 秒作为第 6 段样片，从当前 CQ 往下逐档只测样片，找到原来 5 段都达标、第 6 段平均 ≥ 93 且里面没有这种低分帧密集处的最大 CQ（第 6 段是故意截的最差片段，不看第 5 百分位），最多降 2 档，然后完整重压一次。重压后不再校验，不循环。降到 2 档仍不达标就用最低那档并标“需肉眼检查”、生成截图。只有个别一两帧低分不会触发。用整片当样片的短片本来就整片测过，跳过
- **VMAF**：FFmpeg 支持 CUDA 时，两路视频都用显卡解码（NVDEC），缩放到 1080p 和算 VMAF 在 CPU 上做，分数和全用 CPU 时完全相同；有 libvmaf_cuda 就在显卡上算。解码不了的格式自动改用 CPU。按帧序号对齐，可变帧率不会错位。日志开头会写出用的是哪种
- 自动寻找时不用质量偏移和 4:2:2 加成；GPU 模式每个视频大约多 1～4 分钟，CPU 模式会慢很多

对比截图也可以手动生成（按真实时间戳取同一帧，并用 PSNR 确认两边对齐）：

```powershell
py -3 -m vidpack.compare 原片.mp4 输出.mp4 --at 2:46.1 --at 44
```

### 预测 CQ（不压缩）

想先知道每个视频会用多大的 CQ、压完大约多大，用这个。入口：窗口里的“预测 CQ”按钮、终端菜单的“预测 CQ（不压缩）”、命令行 `--predict-only`。

- **方法**：和自动寻找完全一样（同样的样片、二分法和画质目标），不管“自动寻找”开没开。不写输出文件夹，也不看哪些文件已经压过；试编码放在临时文件夹，结束、出错或中途停止都会删除
- **默认预测**：只测样片。长视频实际压缩时，整片校验可能再降 1～2 档，汇总表里会注明
- **精确预测**（`--exact-predict`）：长视频在临时文件夹完整编码一次（只有画面），走整片校验和降档，得出最终 CQ。临时空间大约和压缩后的文件一样大
- **不预测的文件**：HDR 显示预设 CQ，标“HDR 不预测”；会被直接复制的高效编码文件标“会被跳过”
- **估算大小**：选中那一档样片的码率 × 时长，加上音频；短片用整片当样片，画面部分就是实际大小。长视频的默认预测只从 5 段推算，只能当参考（实测一个 5 分钟视频低估了约 40%，改按压缩比推算也一样）；想要准的大小用“精确预测”
- **大小单位**：界面、汇总表和记录里的大小都是 MiB / GiB（1 MiB = 1024 × 1024 字节），和 Windows 资源管理器里标的“MB / GB”是同一个算法；处理记录里 `_bytes` 结尾的列是字节
- **汇总表**：结束时显示，同时存到 `logs/predictions/predict_<运行时间>.csv`
- **沿用**：文件（大小、修改时间、前后各 1 MiB 的内容）、影响 CQ 的设置和 FFmpeg 版本都没变时，再预测会直接沿用上次的结果，`--force-predict`（“重新预测”）强制重测；**之后正常压缩也直接用预测的 CQ，跳过搜索**，整片校验照常做，记录里写“使用预测结果”
- **记录**：完整预测完的文件才写进处理记录，类型是“预测”，和压缩分开，不计入素材统计

### 处理记录（logs/）

| 文件 | 内容 |
|---|---|
| `vidpack_history.sqlite` | 每个视频一条记录（表 `videos`），每次试编码一条（表 `trials`），每次试编码的每一段一条（表 `trial_segments`），方便以后分析 |
| `vidpack_history.csv` | 同样的记录，每次追加，用 Excel 打开即可 |
| `predictions/` | 每次预测的汇总表 |
| `vidpack_errors.log` | 只有警告和错误 |

每条记录包括：处理时间、原文件和输出文件名、相机、ISO、分辨率、帧率、时长、HDR 类型、原编码格式、位深、色度采样、原码率、源 bpp 和大小；编码器、基准 CQ、偏移、实际 CQ、CQ 来源、AQ、是否自动寻找；样片位置、自动寻找耗时、每次试编码每一段的 VMAF 平均 / 第 5 百分位、卡住的片段、最低 3 帧、需肉眼检查、整片校验结果和降档（触发处、降档前 CQ、降了几档）；输出大小、压缩率、耗时、状态；vidpack、FFmpeg、显卡和驱动版本；记录类型（压缩 / 预测）、预测方式、估算输出大小、文件指纹、设置哈希。

`logs/` 在 `.gitignore` 里，绝不提交。续跑清单仍在 `output/`：它只管“哪些已经压过”。

## 依赖

- Python 3.10+（Windows 上用 `py -3`）
- [FFmpeg](https://ffmpeg.org/) 含 ffprobe。查找顺序：`app/settings.local.json` 的 `tools.ffmpeg_dir` → `app/tools/` 文件夹 → PATH
- [ExifTool](https://exiftool.org/)（可选，强烈建议）：放在 `app/tools/exiftool/exiftool.exe` 或 PATH。没有时跳过元数据补写，不会中断

核心引擎和命令行只用 Python 标准库；窗口需要 pywebview，终端菜单需要 questionary（见 `app/requirements.txt`）。

## 设置文件（在 app/ 里）

- `settings.json`：通用默认值（默认输入 / 输出文件夹、文件名模板、设备代码、Log 识别规则等），随仓库提交
- `settings.local.json`：只属于你这台电脑的设置（例如 FFmpeg 路径），**不进 git**。复制 `settings.local.example.json` 改名后只写需要改的键，会覆盖 `settings.json` 里的同名值
- 命令行 `--settings 文件`：再叠加在上面两个之上，也只需写要改的键；这台电脑的 FFmpeg 路径等设置不会丢

## 命令行

在 `app/` 文件夹里运行：

```powershell
py -3 -m vidpack                                        # input/ → output/，GPU（NVENC HEVC）
py -3 -m vidpack "D:\Videos\2026"                       # 指定文件夹，输出到 D:\Videos\2026_vidpack
py -3 -m vidpack --test-seconds 20                      # 每个文件只压前 20 秒
py -3 -m vidpack --mode cpu                             # x265，体积最小但很慢
py -3 -m vidpack --codec av1                            # NVENC AV1（RTX 40 系及以后）
py -3 -m vidpack --aq                                   # 开 AQ
py -3 -m vidpack --auto-cq                              # 自动寻找 CQ（每段 93 / 90，所有长度，范围 24～36）
py -3 -m vidpack --predict-only                         # 只预测 CQ 和大小，不压缩（加 --exact-predict 更准，--force-predict 重测）
py -3 -m vidpack --dry-run                              # 只看文件名计划
py -3 -m vidpack --check                                # 检查工具和 GPU 编码器
py -3 -m vidpack.gui                                    # 窗口（和双击 vidpack-gui.cmd 一样）
py -3 -m vidpack.menu                                   # 终端菜单（和双击 vidpack.cmd 一样）
```

| 选项 | 说明 |
|---|---|
| `-o, --output` | 输出文件夹（默认：不写输入时是 `output/`，写了输入时是它旁边的 `<名>_vidpack`） |
| `--quality-offset N` | + 更小 / 质量更低，- 更大 / 质量更高 |
| `--larger copy\|keep\|discard` | 压完不比原文件小时：复制原片（默认）/ 保留并警告 / 删除并记下来下次不再压（旧参数 `--discard-larger`、`--keep-larger` 仍可用） |
| `--efficient copy\|encode` | 源已是低 bpp 的 HEVC/AV1 时：直接复制原片（默认）/ 照常压缩 |
| `--redo-changed` | 已完成的文件如果当时的编码设置不同，就重新压（默认跳过） |
| `--type LOG` | 强制所有文件的类型（识别不了的 Log 素材）；也可以在 `settings.json` 的 `type_rules` 里按文件夹指定 |
| `--aq` | GPU 开 spatial + temporal AQ；CPU 用加强的 AQ。默认关，快速测试时固定关 |
| `--auto-cq` | 自动寻找 CQ。默认关，快速测试时固定关 |
| `--target-vmaf N` / `--target-p5 N` | 自动寻找的目标：每段 VMAF 平均 / 第 5 百分位（默认 93 / 90；旧参数 `--target-low` 仍可用） |
| `--auto-min-seconds S` | 短于 S 秒的视频用预设（默认 0：都寻找） |
| `--auto-range LO-HI` | 搜索范围，例如 `24-36`（默认 预设 −5 ～ +7） |
| `--predict-only` | 只预测 CQ 和大小，不压缩，不写输出文件夹 |
| `--exact-predict` | 精确预测：长视频在临时文件夹完整编码一次，走整片校验和降档（默认关） |
| `--force-predict` | 重新预测，不沿用上次的结果 |
| `--no-full-check` | 关掉整片校验（默认开：≥ 60 秒的视频逐帧校验，必要时降档重压一次） |
| `--full-check-min-seconds S` / `--low-frame-vmaf N` / `--low-frame-share R` | 整片校验的长度门槛（默认 60）、低分帧分数（默认 87）、1 秒内低分帧占比（默认 0.3） |

不带任何参数运行，和菜单的“快速开始”一样：预设 CQ，不开 AQ，不自动寻找。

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
- `vidpack_manifest.json`：断点续跑清单（源路径 + 大小 + 修改时间 + 编码设置 → 输出）。按它判断“已完成”，不看文件名

处理记录不再放在输出文件夹里，统一写进项目的 `logs/`（见上文）。

## 开发

### 选项表（app/vidpack/options.py）

所有面向用户的选项只在 `options.py` 里定义一次：命令行参数、终端菜单的行和选项、记住的设置（`settings.local.json`）、等效命令，都由它生成。显示条件（例如“自动寻找开了才显示目标”）、按 GPU / CPU 变化的文字、默认值来自 `settings.json` 的哪一项，全都写成数据，不写成函数。

新增一个参数：在 `OPTIONS` 里加一条（键名、分组、类型、选项、默认值、命令行参数名、对应的 `JobOptions` 字段），再在引擎里读取这个字段。命令行、终端菜单和窗口会自动出现它。

### 分层

| 层 | 文件 | 做什么 |
|---|---|---|
| 引擎 | `app/vidpack/core/` | 扫描、命名、编码、自动寻找、记录。不打印，通过事件报告进度，通过 CancelToken 停止 |
| 选项表 | `app/vidpack/options.py` | 所有选项的数据（见上） |
| 应用层 | `app/vidpack/app.py` | 窗口和菜单共用：读写设置、检查编码器、生成预览、开始 / 停止运行、统计和记录表格。只返回数据，不画界面 |
| 命令行 | `app/vidpack/cli.py` | `py -3 -m vidpack` |
| 终端菜单 | `app/vidpack/menu.py` | questionary 外壳 |
| 窗口 | `app/vidpack/gui.py` + `gui_assets/` | pywebview 外壳。页面（HTML / CSS / JS）内嵌进窗口，不开端口、不加载外部资源；JS 只按应用层给的数据画控件 |


```powershell
cd app
py -3 -m unittest discover tests
```

核心引擎（`app/vidpack/core`）和外壳（命令行、终端菜单、窗口）分开：引擎不打印任何东西，进度通过事件回调报告，停止通过 CancelToken（试编码期间也能立即停）。

最早的 PowerShell 版脚本 `Compress-Videos.ps1` 已被 vidpack 取代并删除，编码参数已搬进 `app/presets.json`，需要时可以在 git 历史里找到。

## 许可证

MIT
