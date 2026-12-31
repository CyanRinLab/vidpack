# 给 AI agent 的项目说明

先读这一份，再按需要读别的。这里写整体框架、怎么改、不能碰的规则。

| 文件 | 什么时候读 |
|---|---|
| `AGENTS.md`（本文） | 每次开始前 |
| [README.md](README.md) | 要知道某个功能对用户的表现、选项、命令行参数 |
| [docs/project_history.md](docs/project_history.md) | 要知道项目怎么走到今天、用户提过什么要求、哪些事讨论过但没做 |
| [docs/decisions.md](docs/decisions.md) | 要改自动寻找 CQ、整片校验、预测、成品检查之前，先看当时的规则、原因和实测数据 |
| [app/docs/claude_code_prompt_v3.md](app/docs/claude_code_prompt_v3.md) | 最初的需求。和后面的决定冲突时，以后面的为准 |

代码和文档不一致时，以代码为准，并把文档改对。

## 项目是什么

Windows 上的视频批量压缩工具，用于长期归档。Python 3.10+ 调用 FFmpeg，输出 10-bit HEVC / AV1，保留 HDR、色彩标签和拍摄元数据，按拍摄时间重新命名。最重要的两条：**原片绝不修改或删除；有问题的成品绝不当成好的交出去。**

用户说中文，界面和文档都是中文；代码、注释和提交说明是英文。

## 用户定下的规则

**文件安全**
- 绝不修改、改名、删除原片。注意硬链接：写硬链接就是写原片。
- 绝不覆盖已有文件，重名加 `_2`、`_3`。
- 永久删除任何东西之前先问用户。

**改代码**
- 不改 `app/presets.json` 里的预设值，除非用户明确要求。
- 用整块替换，不用 sed。
- 新功能先给计划，用户同意后再写；分阶段做的，每个阶段提交前先报告结果。
- 修 bug 先写一个会失败的测试，再修。
- 用户很在意压缩时间：不要加明显拖慢的步骤；必须加时，先量出代价告诉用户。
- `core/`、`verify.py`、`options.py`、`app.py`、`cli.py` 只用标准库。questionary 只在 `menu.py` 用，pywebview 只在 `gui.py` 用。
- 窗口只加载本地文件，不开端口，不连外网。

**Git**
- 推送前必须得到用户同意；每次同意只管当次。强制推送也一样。
- 代码、测试、文档分开提交。每个提交单独检出都要能运行、测试通过。
- 提交和 PR 都不加 `Co-Authored-By` 或其他 AI 署名行。
- 提交前做隐私检查：用户名、本机路径、真实拍摄时间、GPS、设备序列号、邮箱。仓库以后可能公开。
- 绝不提交视频、样片、测试结果、`logs/`、`settings.local.json`、FFmpeg / ExifTool 程序。

## 整体框架

```
vidpack-gui.cmd → gui.py  ┐
                          ├→ app.py（Session）┐
vidpack.cmd     → menu.py ┘                   ├→ core/pipeline.py（BatchRunner）→ FFmpeg / ExifTool
                  cli.py  ────────────────────┘   core/predict.py（PredictRunner，只预测）
        选项都来自 options.py                      成品检查 verify.py
```

- 引擎不打印、不读输入。进度通过 `core/events.py` 的事件发出，停止通过 `CancelToken`。
- 窗口、菜单、命令行都只是外壳。选项先变成同一套命令行参数，再变成 `JobOptions` 交给引擎。
- 数据和代码分开：编码参数在 `presets.json`，其他默认值在 `settings.json`，选项在 `options.py`。

### 文件一览（`app/vidpack/`）

| 文件 | 负责什么 |
|---|---|
| `options.py` | 选项表。命令行参数、菜单、窗口、记住的选择都由它生成 |
| `app.py` | 窗口和菜单共用的应用层，只返回数据 |
| `cli.py` / `menu.py` / `gui.py` + `gui_assets/` | 三个外壳 |
| `verify.py` | 原片和成品的完整解码、对比、流的取舍 |
| `compare.py`、`core/compare.py` | 原片与成品的左右对比截图 |
| `core/pipeline.py` | 主流程，最大的文件。`BatchRunner.plan()` 做计划，`run()` 执行，`_encode_one()` 处理一个文件 |
| `core/predict.py` | 只预测 CQ，不压缩 |
| `core/quality.py` | VMAF 计算、选样片、搜索 CQ、低分帧规则、降档 |
| `core/backends.py` | 编码器（NVENC / CPU）检测、AQ 参数 |
| `core/probe.py`、`classify.py`、`naming.py` | 读文件信息；判断 HDR / Log / 设备；拍摄时间和文件名 |
| `core/metadata.py`、`exiftool.py` | 元数据复制和核对 |
| `core/tag.py`、`exiftool_vidpack.config` | 成品里的处理标签；让 ExifTool 认识 `vidpack` 这个键 |
| `core/manifest.py` | 续跑清单 `logs/manifests/<文件夹名>_<路径哈希>.json`，每个输出文件夹一份：哪些已经压过。换电脑时要一起带走，否则已压过的视频会重新压缩。旧版本放在输出文件夹里的 `vidpack_manifest.json` 由正式压缩迁移 |
| `core/history.py` | `logs/` 里的处理记录（sqlite、csv）和素材统计 |
| `core/project_info.py` | 把压缩汇总写进项目文件夹 `_info.json` 的 `extra.vidpack`，只通过 `folder-naming` skill 的脚本写 |
| `core/identity.py` | 文件指纹和设置哈希：旧预测还能不能用 |
| `core/config.py`、`tools.py`、`filters.py`、`events.py` | 读设置；找 FFmpeg / ExifTool；滤镜链；事件 |

独立的调参工具在 `app/tools/tuning/`，VMAF 和搜索代码与引擎共用 `core/quality.py`。

### 一个文件的处理顺序

1. 扫描、读信息、分类、起名。清单里已完成的跳过；已经很高效的 HEVC / AV1、宽高是奇数的直接复制。
2. 独占创建 `<名>.partial.mp4`；已经存在就拒绝，不碰它。
3. 完整解码原片。损坏就报错，不输出也不复制。
4. 定 CQ：用预设，或手动指定的值（不加任何偏移），或沿用预测，或自动寻找（5 段样片试编码并测 VMAF）。HDR 不自动寻找，用预设。
5. 完整编码，复制元数据，同一步写处理标签（比原片小的才写）。
6. 成品检查：完整解码，和原片对比帧数、时长、音轨、色彩等。通过才改成正式名字；没通过的移到 `logs/failed/`，输出位置放原片。
7. 自动寻找开着时做整片 VMAF 校验。1 秒内低分帧太多就降 1～2 档，完整重压一次，再做一次成品检查。
8. 不比原片小就按设置处理（默认换成原片副本）。写清单和处理记录。

目前一次只处理一个文件。

### 设置从哪里来

`settings.json` ← `settings.local.json`（只在这台电脑，不进 git）← `--settings 文件`，后面的覆盖前面的。

**容易踩的坑：** 菜单和窗口记住的选择存在 `settings.local.json` 的 `menu` 里，**命令行不读这一段**。所以同一台电脑上，从窗口和从命令行跑，画质目标可能不同。替用户用命令行压缩时，先看 `menu` 里的目标，需要一致就用参数写明，例如 `--auto-cq --target-vmaf 94`。

## 想改什么，去哪里改

| 目的 | 位置 |
|---|---|
| 加一个用户选项 | `options.py` 的 `OPTIONS` 加一条 + `JobOptions` 加字段 + 引擎读取它。三个外壳会自动出现 |
| 新的编码参数组合 | `presets.json`（先问用户） |
| 新的显卡编码器（QSV / AMF） | `core/backends.py` 加一个类，`presets.json` 加预设 |
| 样片怎么选 | `core/quality.py` 的 `plan_segments`、`darkest_smooth` |
| CQ 怎么搜索、什么算达标 | `core/quality.py` 的 `bisect_search`、`_next_q`、`max_trials`、`SegResult.passes` |
| CQ 的合法范围、超出校准范围的提示、撞限 | `core/backends.py` 的 `LEGAL_Q`；`pipeline.py` 的 `_cq_range`、`limit_hit` |
| 整片校验和降档 | `core/quality.py` 的 `low_frame_spots`、`step_down`；`pipeline.py` 的 `_full_check`、`_reencode` |
| 成品检查的规则 | `verify.py` 的 `header_problems`、`decoded_problems`、`check_source` |
| 哪些流可以丢 | `settings.json` 的 `streams.drop`；GoPro 的 `gpmd` 由选项 `gopro_data` 决定，核对在 `verify.py` 的 `same_gyro` |
| 新相机的 3 位代码 | `settings.json` 的 `devices` |
| 文件名格式 | `settings.json` 的 `naming`；拍摄时间的来源在 `core/naming.py` 的 `capture_time`，名字里用什么日期和时间在 `name_time`，重名在 `dedupe`。规则跟用户的 `folder-naming` skill 一致，相机代码也以它的名称表为准 |
| `_info.json` 里写什么 | `core/project_info.py` 的 `summary`；脚本限制最多 10 项 |
| 音轨复制还是转码 | `presets.json` 的 `audio`；`pipeline.py` 的 `_audio_plan` |
| 色度抽样，哪个编码器支持什么 | `core/backends.py` 的 `PIX_FMTS`、`used_chroma` |
| 处理标签里写什么 | `pipeline.py` 的 `_tag_text`；绝不能写用户名、路径、原文件名 |
| 滤镜、LUT | `core/filters.py` |

改动时别忘了：

- 改了选样片或达标规则，把 `core/identity.py` 的 `SEARCH_VERSION` 加 1，否则会沿用旧规则的预测。
- 新设置如果影响 CQ 的选择，加进 `AUTO_KEYS`；不影响的不要加。
- 输出文件夹里只放视频，别的文件都写进 `logs/`。唯一的例外是项目文件夹的 `_info.json`。创建 `Manifest` 只读取；移动、改名文件只在 `prepare()` 里，正式压缩才调用。
- 写输出文件一律走 `_claim` / `_publish` / `_remove_own` 这几个函数，不要自己写改名或删除。它们保证不覆盖、不误删。
- VMAF 按帧序号对齐，不按时间戳；可变帧率素材靠这个才不会错位。
- 界面、日志里的大小都是 1024 进制，写 MiB / GiB。
- 选项改名或改类型时，用 `options.py` 的 `saved_as` 接住旧版本记住的选择。
- 改了规则就在 `docs/decisions.md` 末尾追加一条：改了什么、为什么、数据。

## 运行和测试

```powershell
cd app
py -3 -m vidpack --check
py -3 -m vidpack "输入文件夹" -o "输出文件夹" --dry-run
py -3 -m unittest discover tests
```

Windows 上用 `py -3`，不要用 `python`。终端里中文乱码时先设 `PYTHONUTF8=1`。

共 277 个测试。`test_ffmpeg`、`test_fixtures`、`test_faults` 会真的调用 FFmpeg，依次跑约两分钟；按文件分开同时跑约 30 秒。

| 测试文件 | 覆盖什么 |
|---|---|
| `test_gopro.py` | GoPro 数据轨：保留、不保留、没能保留时的提示 |
| `test_naming.py` | 文件名：横竖、尺寸、CMP、编号、同一秒、原名里的日期 |
| `test_project_info.py` | 项目文件夹的压缩汇总 |
| `test_core.py` | 拍摄时间、选项表、清单、搜索和低分帧规则 |
| `test_predict.py` | 预测、预测的沿用（用假编码，很快） |
| `test_robust.py`、`test_faults.py` | 中途停止、磁盘满、文件损坏等故障 |
| `test_manifest.py` | 续跑清单：位置、迁移、损坏、读不了、同一文件夹的不同写法 |
| `test_safety.py` | 不碰原片、不覆盖文件 |
| `test_verify.py` | 成品检查的规则 |
| `test_material.py`、`test_chroma.py` | 手动指定素材类型；色度抽样 |
| `test_tag.py` | 处理标签：内容、隐私、哪些文件不写 |
| `test_cq_mode.py` | 手动 CQ、搜索范围、撞限、试编码次数上限 |
| `test_ffmpeg.py`、`test_fixtures.py` | 真实 FFmpeg + 临时生成的各种怪片段 |

用真实素材实测时：输出到新文件夹；前后核对原片的大小和修改时间（或 SHA-256）；片段越短越好；读 FFmpeg 输出只看摘要和错误行。

**不要让两个 vidpack 同时写同一个输出文件夹**：清单在各自的内存里，会互相覆盖，也会抢文件名。另一个 worktree 有自己的 `logs/`，看不到这里的清单，也不要用它压同一个输出文件夹。临时要并行，就给每个进程不同的输出文件夹和不重复的文件，最后再合并视频和清单。

## 已知的限制和待办

| 问题 | 状态 |
|---|---|
| 一次只压一个视频，双编码器显卡有一个闲着 | 已记录为 issue 10，用户说暂不开始 |
| 降档重压以后不再测整片 VMAF，降 2 档仍不达标时只标“需肉眼检查” | 按用户的设计（不循环） |
| “最复杂”样片按码率选，对恒定码率素材几乎是随机的 | 为了速度没有改，靠整片校验兜底 |
| 为了一小段难画面，整个视频可能用很低的 CQ，体积大增而没有提醒 | 讨论过，没有定规则 |
| 压完比原片大时才换成原片，前面的时间白花 | 实际遇到过，没有讨论过改法 |
| DJI 的数据轨 `djmd`、`dbgi` 不保留。GoPro 的 `gpmd` 可以原样复制，DJI 的没有试过 | 没有做 |
| 默认输出 4:2:0，4:2:2 原片的色度细节会减少，VMAF 看不出来 | 可以用“色度抽样”保留 |
| H.264 / HEVC 的部分损坏在解码时不报错，查不出来 | 格式本身的限制 |
| 没有时区的拍摄时间按这台电脑的时区换算，在别的时区拍的会差几小时 | 没有改 |
