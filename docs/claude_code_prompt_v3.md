项目名叫 vidpack，项目文件夹就是本仓库的根目录。

我要做一个基于 FFmpeg 的视频批量压缩工具。第一版只做命令行（CLI），以后会加图形界面（PySide6）并打包成可分发的软件，所以请从一开始就把“核心引擎”和“外壳（CLI/GUI）”分开。

## 现有代码（请先读完再动手）
- `Compress-Videos.ps1`：我自己测试过的原版脚本，编码参数经过校准（约 VMAF 98）。
- `compress_videos.py` + `presets.json`：它的 Python 改写版，参数和原版一致，修了同名冲突、多音轨判断、压完变大等问题，但我还没在自己电脑上完整测试过。
请以 Python 版为起点，编码参数（x265 CRF 26 / NVENC HEVC CQ 29 / SVT-AV1 CRF 38 / NVENC AV1 CQ 35、10-bit、GOP 2 秒、.partial 临时文件、跳过已完成、时长核对、保留色彩标签和创建时间）默认保持不变。要改参数，先说明理由，等我同意。

## 使用环境
- 我的电脑：Windows，NVIDIA 显卡（具体型号请运行 `nvidia-smi` 查出来告诉我）。
- 素材来源很杂：iPhone（HEVC，可能是杜比视界 / HLG HDR）、富士 X-T5（H.265 或 H.264，10-bit 4:2:2，可能是 F-Log / F-Log2 或 HLG）、其他相机、手机录屏等，有 HDR 也有 SDR。

## 第一版要做到的
1. **两个模式，GPU 为主，参数用我已经测好的：** `gpu`（默认）和 `cpu`。CPU 很慢但体积最小，保留；我平时主要用 GPU。主程序的编码参数一律沿用现有 `presets.json` 里我测好的值（NVENC HEVC CQ 29 / NVENC AV1 CQ 35 / x265 CRF 26 / SVT-AV1 CRF 38，p7、tune hq、multipass fullres、lookahead 32、GOP 2 秒等），一个字都不要改，把它作为默认方案保存好。所有参数都在 `presets.json` 里，以后我自己调。
   - 显卡支持 AV1 编码（RTX 40 系及以后）时，`gpu` 模式可以用 `--codec av1` 选 AV1，默认仍是 HEVC。
   - 现在是我自己用的版本，硬件只需要处理两种情况：有可用的 NVENC 就用，没有就提示并改用 CPU。判断 NVENC 能不能用，要做 1 秒的测试编码，不能只看 `ffmpeg -encoders` 的列表。Intel / AMD / Mac 的支持以后再加，代码结构上留好位置即可。

2. **另做一个独立的测试工具（这次写好，但主程序不调用它）：** 放在单独的 `tools/tuning/` 文件夹，单独运行，不影响主程序。它用来以后寻找更好的参数：
   - 用 2～3 个样片（放进 `tools/tuning/samples/`，各截 15～20 秒），对指定编码器用二分法搜索质量值（NVENC 的 `-cq`、CPU 的 `-crf`，结构上方便以后加 QSV / AMF），找到满足“VMAF 平均 ≥ 95 且 1% 最低帧 ≥ 90”的最大压缩值，同时记录速度和体积。目标 VMAF 可以改。
   - 也能对比参数组合的效果，例如 `-spatial-aq 1`、`-temporal-aq 1`、`-aq-strength`、`-bf 4` + `-b_ref_mode middle`、更大的 `-rc-lookahead`、GOP 2 秒 / 4 秒 / 5 秒，输出一张表：体积、VMAF、速度。显卡不支持的参数自动跳过并注明。
   - VMAF 对 HDR 不准，用 SDR 样片测，结果里注明。需要带 libvmaf 的 FFmpeg（例如 gyan.dev 的 full 版），缺少时给出清楚的提示。
   - 结果保存成 `tools/tuning/results/日期_显卡型号.json` 和一份 CSV。**它不会自动修改主程序的 `presets.json`**，只在最后打印出建议的预设片段，由我决定要不要手动换上。

3. **按素材类型分别处理（先用 ffprobe 分析每个文件）：**
   - SDR 8-bit / 10-bit：照常压，输出 10-bit。
   - HLG（arib-std-b67）和 HDR10 / PQ（smpte2084）：保留 HDR，不做色调映射。保留 color_primaries / transfer / matrix / range 标签；HDR10 的母版显示元数据（mastering display）和 MaxCLL/MaxFALL 也要带过去。请实际验证你用的编码器（尤其是 hevc_nvenc）能不能把这些元数据写进输出，用 ffprobe 检查结果；写不进去就在日志里明确警告，不要静默丢掉。
   - 杜比视界（iPhone 常见 Profile 8.4，底层是 HLG）：如果当前 FFmpeg 版本无法保留 DV RPU，就按 HLG 压，并在日志中注明“杜比视界层已丢失，按 HLG 保留”。
   - Log 素材（F-Log 等）：当普通 10-bit 素材压，不套任何 LUT，保持可调色。
   - 4:2:2 / 4:4:4：NVENC 多数不支持 4:2:2 编码，转为 4:2:0 10-bit，并沿用现有的“4:2:2 质量加成”。
   - 可变帧率（手机常见）：保持原始时间戳，不要强行改成固定帧率导致音画不同步。
4. **元数据尽量全部保留：** 作者、相机品牌型号、拍摄时间、GPS 位置等。
   - FFmpeg 端：`-map_metadata 0`，并用 `-movflags use_metadata_tags` 保留 iPhone 的 `com.apple.quicktime.*` 键（包括 `location.ISO6709`、`creationdate`、`make`、`model`）。
   - FFmpeg 会丢掉一部分相机厂商的元数据（例如富士的 maker notes / XMP），所以压缩后用 ExifTool 执行一次 `exiftool -tagsFromFile 源文件 -all:all -overwrite_original 输出文件` 补回。元数据只需要写进视频文件本身，不需要额外的旁车文件（.xmp）。
   - ExifTool 查找顺序是“程序自带的 tools 文件夹 → PATH”（Windows 版是单独的 exiftool.exe）。找不到时只跳过这一步并在日志里提示，不中断。
   - 除了 Python 标准库、FFmpeg/ffprobe、ExifTool 之外，第一版不要引入其他依赖。如果你认为确实需要某个包，先说明理由。
   - 同时保留文件系统的创建时间和修改时间。
   - 写一个小检查：压缩后对比源文件和输出文件的关键元数据（时间、GPS、型号），有缺失就写进日志。
5. **兼顾可编辑性（次要，不能明显增加体积）：** 保持 GOP 2 秒、HEVC 用 `hvc1` 标签，确保 Premiere / DaVinci Resolve / Final Cut 能直接导入。容器默认 MP4；如果 MOV 对保留元数据明显更好，请告诉我并说明理由。
6. **文件夹结构：**
   - 输入：一个输入文件夹，里面可以有多层子文件夹，递归扫描所有视频。
   - 输出：统一放进一个新的输出文件夹，子文件夹结构照原样复制（不要全部摊平）。原文件绝不修改、绝不删除。
   - 生成一个 CSV 清单：原路径、新文件名、来源设备、HDR 类型、编码器、原大小、新大小、压缩率、耗时、状态（成功 / 跳过 / 失败 / 比原文件大）。
7. **有意义且尽量短的文件名：** 默认格式如下，并做成可配置的模板：
   `YYMMDD_HHMM_来源_类型.mp4`，例如 `261217_1430_IPH_HDR.mp4`、`261103_0915_XT5_LOG.mp4`。
   - 时间：优先用拍摄时间（iPhone 用 `com.apple.quicktime.creationdate`，它带本地时区；`creation_time` 是 UTC，要换算成本地时间），都没有时才用文件修改时间。
   - 来源：从 make/model 映射成 3 个字母，映射表放在配置文件里，例如 iPhone→IPH、X-T5→XT5，识别不了的用 `CAM` 或 `UNK`。
   - 类型：`SDR` / `HDR`（PQ）/ `HLG` / `DV` / `LOG`，SDR 也可以选择省略不写。
   - 时间只精确到分钟，同一分钟拍多段很常见，所以重名时依次加 `_2`、`_3`（按拍摄时间先后排序，保证每次运行编号一致）。原文件名记录在 CSV 里，同时写进输出文件的 comment 元数据。
8. **保留现有的好设计：** 断点续跑（跳过已完成；因为输出文件名不再等于原文件名，判断“已完成”要靠一份记录源文件路径、大小、修改时间和输出文件的清单，不能只看文件名）、单个文件失败不影响整批、实时进度（`-progress pipe:1`）、压完比原文件大时警告（可选丢弃），并记录被丢弃的文件，避免下次重复压缩。

## 现在不用做，但架构上要留好位置
- 以后要批量套用 `.cube` LUT（FFmpeg 的 `lut3d` 滤镜），所以滤镜链要做成可插拔的。
- 以后要加 GUI，核心模块不要依赖 print/input，进度用回调或事件报告。
- 以后可能要分发：FFmpeg 和 ExifTool 的查找顺序是“程序自带的 tools 文件夹 → PATH”，现在只要找到我电脑上的就行，不用做打包。

## 工作方式
1. 先不要写代码。读完现有代码后，给我一份计划：模块结构、文件列表、每个需求怎么实现、你发现的风险或者需要我决定的地方。我确认后再开始。
2. 写完后，用几个短样片测试（可以用 `--test-seconds 20`）：至少一个 iPhone HDR、一个 X-T5 的 4:2:2 或 Log、一个 SDR。每个都用 ffprobe 和 ExifTool 对比源文件和输出的色彩信息、HDR 元数据、GPS、拍摄时间，然后把结果列给我。
3. 测试工具用一个样片跑通一次即可，证明它能正常工作，不用跑完整的搜索。
4. 最后告诉我：改了哪些文件、怎么运行、还有哪些没测到。

## GitHub 仓库
动手写代码之前，先把项目放进 GitHub：
1. 检查 `git config user.name` 和 `user.email` 是否已设置，没有就停下来问我。
2. 在当前文件夹初始化 git，建好 `.gitignore`：忽略所有视频文件（mp4、mov、mkv 等）、输出文件夹、`tools/tuning/samples/`、`tools/tuning/results/`、日志、`__pycache__`、ffmpeg 和 exiftool 的可执行文件。
3. 加一个简短的 README.md 和 MIT 许可证。
4. 用已登录的 gh 执行 `gh repo create vidpack --private --source . --push`，建成**私有**仓库，把现有代码作为第一次提交推上去。
5. 之后每完成一个功能单独提交一次，提交说明写清楚改了什么，推送前先告诉我。
