"""Every user-facing option, defined once, as data.

The command line (argparse), the terminal menu, the GUI and the remembered choices
(settings.local.json "menu") are all built from OPTIONS and GROUPS below.
Standard library only.

Adding an option = one entry in OPTIONS + reading its JobOptions field ("job") in the engine.

Data conventions (no per-option Python code):
  text      A text field is one of
              "plain text {placeholder}"                 placeholders come from context()
              {"by": "mode", "gpu": "...", "cpu": "..."}  pick by the value of a state key
              [{"if": cond, "text": ...}, ..., {"text": ...}]   first case whose condition holds
  cond      {"key": value} or {"key": [value, ...]}; every key must match.
            A key written "!key" must NOT match.
  show_if   cond: the option only applies (shown, passed to the engine) when it holds.
  notes     [{"if": cond, "text": "..."}]: remarks shown after the value.
  saved_as  {"key": "old_key"} plus "map" (old value -> value) or "index" (part of an old list):
            how older versions remembered it.
  off_in_test  True, or the list of values a quick test does not use (it takes the default instead).
  default   the value; "default_from" reads settings.json instead ("section.key"),
            optionally through "default_map" (settings value -> option value) or "default_sign".
  cli       {"flag": "--x"} | {"positional": True}; "switch": True for on/off flags;
            "always": True to always write it in the equivalent command;
            "aliases": [{"flag": "--old", "value": v}] for older flag names;
            "more_choices": [...] values only the command line takes.
  types     choice   one of "choices" ([{"value", "label", "help"}])
            qoffset  integer offset to the preset quality, choices built from min..max
            number   float/int with "suggest" values and an optional "custom" entry
            qrel     integer relative to the preset quality; shown and passed as an absolute value
            dir      folder path; "" = the default folder
"""
from __future__ import annotations

import copy
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

QUICK_TEST_SECONDS = 20

GROUPS: List[Dict[str, Any]] = [
    {"key": "encode", "label": "编码"},
    {"key": "quality", "label": "质量"},
    {"key": "auto", "label": "CQ 模式", "submenu": True,
     "summary": [{"if": {"cq_mode": "preset"}, "text": "预设 {q_word}"},
                 {"if": {"cq_mode": "manual"}, "text": "手动 {q_word} {manual}"},
                 {"if": {"full_check": True},
                  "text": "自动：每段 VMAF ≥ {target_mean:g}，第5百分位 ≥ {target_p5:g}，{auto_min}，{q_word} {lo}～{hi}，整片校验"},
                 {"text": "自动：每段 VMAF ≥ {target_mean:g}，第5百分位 ≥ {target_p5:g}，{auto_min}，{q_word} {lo}～{hi}"}],
     "help": "预设：用 presets.json 里的 {q_word}。手动：所有文件用你填的 {q_word}，不搜索，也不加任何偏移。"
             "自动：抽 5 段样片（3 段均匀分布 + 最复杂 + 最暗最平滑），每段都要分别达标；从中间一档试起，按离目标的差距跳到下一档，"
             "找出满足画质目标的最大 {q_word}。切不出 5 段（短于 24 秒）的视频用整片当样片。"
             "HDR（HLG / PQ / 杜比视界）直接用预设；寻找时不用质量偏移和 4:2:2 加成。"},
    {"key": "advanced", "label": "高级", "submenu": True,
     "summary": "压完更大时{larger_short} · 源已高效时{efficient_short} · 已完成的{redo_short}",
     "help": "文件处理方式和输入、输出文件夹。"},
    # own_page: not part of 定制; the menu and the GUI show it on the prediction page
    {"key": "predict", "label": "预测 CQ（不压缩）", "own_page": True,
     "help": "只找出每个视频该用的 {q_word}，估算压完多大，不生成压缩文件。画质目标沿用“定制 → CQ 模式”"
             "里的设置。之后用“自动找 {q_word}”压缩同一个文件时，文件、设置、FFmpeg 都没变就直接用预测结果，不再搜索。"},
]

# One-line description of the current settings (top of the custom menu, GUI header).
SUMMARY = [
    {"if": {"cq_mode": "manual"}, "text": "{mode_short} {codec_short} · 手动 {q_word} {manual} · AQ {aq_short}"},
    {"if": {"cq_mode": "auto"}, "text": "{mode_short} {codec_short} · 自动寻找 {q_word} {lo}～{hi} · AQ {aq_short}"},
    {"text": "{mode_short} {codec_short} · 实际 {q_word} {actual} · AQ {aq_short} · 自动寻找 关"},
]

OPTIONS: List[Dict[str, Any]] = [
    # ---------------------------------------------------------------- 编码
    {"key": "mode", "group": "encode", "label": "编码方式", "type": "choice", "default": "gpu",
     "check": "encoder",
     "choices": [{"value": "gpu", "label": "GPU（NVIDIA NVENC）", "short": "GPU", "help": "快"},
                 {"value": "cpu", "label": "CPU（x265 / SVT-AV1）", "short": "CPU", "help": "体积最小，但慢很多"}],
     "cli": {"flag": "--mode", "always": True},
     "cli_help": "gpu = NVENC，快（默认）；cpu = x265/SVT-AV1，体积最小但很慢",
     "job": "mode"},
    {"key": "codec", "group": "encode", "label": "编码格式", "type": "choice", "default": "hevc",
     "check": "encoder",
     "choices": [{"value": "hevc", "label": "HEVC（H.265）", "short": "HEVC", "help": "兼容性好，几乎所有设备都能播"},
                 {"value": "av1", "label": "AV1", "short": "AV1", "help": "体积更小，较新的设备才能播放"}],
     "cli": {"flag": "--codec", "always": True},
     "cli_help": "默认 hevc；av1 需要较新的设备播放",
     "job": "codec"},
    {"key": "force_type", "group": "encode", "label": "素材类型", "type": "choice", "default": "auto",
     "choices": [{"value": "auto", "label": "自动", "help": "按文件里的信息识别"},
                 {"value": "LOG", "label": "LOG", "help": "识别不了的 Log 原片，例如 DJI D-Log M"},
                 {"value": "SDR", "label": "SDR", "help": "普通画面、调色后的成片"}],
     "help": "对这次的所有文件生效。只改文件名后缀、统计类别和记录，不改画面，也不改色彩信息。"
             "已完成的文件不会因为改了它而重压或改名。",
     "cli": {"flag": "--type", "more_choices": ["HDR", "HLG"]},
     "cli_help": "素材类型：auto = 自动识别（默认），LOG / SDR 等 = 手动指定所有文件（只改文件名、统计和记录）",
     "job": "force_type"},

    {"key": "chroma", "group": "encode", "label": "色度抽样", "type": "choice", "default": "420",
     "choices": [{"value": "420", "label": "4:2:0", "help": "体积最小，所有播放器都支持"},
                 {"value": "422", "label": "4:2:2", "help": "保留 4:2:2 原片的颜色细节，体积更大"},
                 {"value": "444", "label": "4:4:4", "help": "保留 4:4:4 原片的颜色细节，体积更大"}],
     "help": "原片没有那么多色度时，按原片的来。AV1 只支持 4:2:0，显卡不支持时开始前就会报错。"
             "4:2:2 / 4:4:4 很多手机和电视不能播放。",
     "cli": {"flag": "--chroma"},
     "cli_help": "色度抽样：420（默认）/ 422 / 444；高于原片时按原片的，编码器不支持就报错",
     "job": "chroma"},

    # ---------------------------------------------------------------- 质量
    {"key": "quality_offset", "group": "quality", "label": "质量", "type": "qoffset", "default": 0,
     "min": -3, "max": 3,
     "choice_label": "{value:+d}   {q_word} {q}",
     "choice_help": {"-3": "最清晰，体积最大", "0": "默认", "3": "最省空间，画质最低"},
     "summary": "基准 {q_word} {base}，偏移 {offset:+d} → 实际 {q_word} {actual}{q422}",
     "notes": [{"if": {"cq_mode": "auto"}, "text": "自动寻找时不用"},
               {"if": {"cq_mode": "manual"}, "text": "手动指定 {q_word} 时不用"}],
     "help": "偏移越小越清晰、体积越大。",
     "cli": {"flag": "--quality-offset", "metavar": "N"}, "cli_help": "+ = 更小/质量更低，- = 更大/质量更高",
     "job": "quality_offset"},
    {"key": "aq", "group": "quality", "label": "自适应量化 AQ", "type": "choice", "default": False,
     "off_in_test": True,
     "choices": [{"value": False, "label": {"by": "mode", "gpu": "关", "cpu": "默认"},
                  "help": {"by": "mode", "gpu": "不开 AQ（默认）", "cpu": "x265 / SVT-AV1 自带的 AQ，参数不变"}},
                 {"value": True, "label": {"by": "mode", "gpu": "开", "cpu": "加强"},
                  "help": {"by": "mode", "gpu": "NVENC spatial + temporal AQ：细节和暗部分配更多码率",
                           "cpu": "x265 aq-mode=3、SVT-AV1 enable-variance-boost=1"}}],
     "help": "当前 FFmpeg 或显卡不支持时会自动去掉并提示。快速测试时固定不用。",
     "cli": {"flag": "--aq", "switch": True},
     "cli_help": "自适应量化：GPU 开 spatial+temporal AQ，CPU 用加强的 AQ（默认关；快速测试时固定关）",
     "job": "aq"},

    # ---------------------------------------------------------------- CQ 模式
    {"key": "cq_mode", "group": "auto", "label": "CQ 模式", "type": "choice", "default": "preset",
     "off_in_test": ["auto"], "saved_as": {"key": "auto_cq", "map": {"True": "auto", "False": "preset"}},
     "choices": [{"value": "preset", "label": "预设", "help": "用预设 {q_word} {base}"},
                 {"value": "auto", "label": "自动找 {q_word}", "help": "每个视频按画质目标找 {q_word}"},
                 {"value": "manual", "label": "手动指定", "help": "所有文件用你填的 {q_word}"}],
     "help": {"by": "mode", "gpu": "", "cpu": "自动：CPU 模式试编码很慢，每个视频可能要多花 10 分钟以上。"},
     "cli": {"flag": "--cq-mode", "aliases": [{"flag": "--auto-cq", "value": "auto"}]},
     "cli_help": "CQ 从哪来：preset = 预设（默认），auto = 每个视频按画质目标自动寻找（快速测试时不用），manual = 用 --cq 的值",
     "job": "cq_mode"},
    {"key": "manual_cq", "group": "auto", "label": "手动 CQ", "type": "number", "int": True, "default": None,
     "show_if": {"cq_mode": "manual"}, "empty": "还没有填",
     "custom": {"min": 0, "max": 63, "unit": ""},
     "help": "整数，越小越清晰、体积越大。能用的范围由编码器决定（NVENC HEVC 1～51、AV1 1～63、x265 0～51）。"
             "实测过的范围是 {cal_lo}～{cal_hi}，超出时开始前会提示一次。",
     "cli": {"flag": "--cq", "metavar": "N"},
     "cli_help": "手动指定所有文件的 CQ / CRF（整数）；写了它就是 --cq-mode manual",
     "job": "manual_cq"},
    {"key": "measure_vmaf", "group": "auto", "label": "压完测一次 VMAF", "type": "choice", "default": False,
     "show_if": {"cq_mode": "manual"},
     "choices": [{"value": False, "label": "关", "help": "不测，最快"},
                 {"value": True, "label": "开", "help": "逐帧测整片，只记录分数，不改变 {q_word}"}],
     "help": "HDR 不测。",
     "cli": {"flag": "--measure-vmaf", "switch": True},
     "cli_help": "手动 CQ：压完后逐帧测一次整片 VMAF，只记录（默认关；HDR 不测）",
     "job": "measure_vmaf"},
    {"key": "target_mean", "group": "auto", "label": "VMAF 平均目标", "type": "number", "default": 93.0,
     "default_from": "auto_cq.target_mean", "show_if": {"cq_mode": "auto"},
     "suggest": [{"value": 90.0, "label": "90 — 更省空间"}, {"value": 93.0, "label": "93"},
                 {"value": 95.0, "label": "95 — 更高画质"}],
     "custom": {"min": 50, "max": 100, "unit": ""},
     "help": "每一段样片的 VMAF 均值都要达到。",
     "cli": {"flag": "--target-vmaf", "metavar": "N"}, "cli_help": "自动寻找：每段 VMAF 均值目标（默认 93）",
     "job": "target_mean"},
    {"key": "target_p5", "group": "auto", "label": "第 5 百分位帧目标", "type": "number", "default": 90.0,
     "default_from": "auto_cq.target_p5", "show_if": {"cq_mode": "auto"}, "old_keys": ["target_low"],
     "suggest": [{"value": 88.0, "label": "88 — 更省空间"}, {"value": 90.0, "label": "90"},
                 {"value": 93.0, "label": "93 — 更高画质"}],
     "custom": {"min": 50, "max": 100, "unit": ""},
     "help": "每一段样片里最差的 5% 画面也要达到的分数，防止个别场景明显变糊。",
     "cli": {"flag": "--target-p5", "old_flags": ["--target-low"], "metavar": "N"},
     "cli_help": "自动寻找：每段第 5 百分位帧目标（默认 90）",
     "job": "target_p5"},
    {"key": "auto_min_seconds", "group": "auto", "label": "长度阈值", "type": "number", "default": 0.0,
     "default_from": "auto_cq.min_duration_seconds", "show_if": {"cq_mode": "auto"},
     "suggest": [{"value": 0.0, "label": "0 — 所有 SDR 视频都寻找"}, {"value": 30.0, "label": "30 秒"},
                 {"value": 60.0, "label": "1 分钟"}, {"value": 120.0, "label": "2 分钟"},
                 {"value": 300.0, "label": "5 分钟"}],
     "custom": {"min": 0, "max": 600, "unit": "分钟", "scale": 60},
     "help": "更短的视频直接用预设 {q_word}。切不出 5 段不重叠样片的短片，用整片当唯一的样片。",
     "cli": {"flag": "--auto-min-seconds", "metavar": "S"},
     "cli_help": "自动寻找：短于这个长度的视频直接用预设（默认 0 = 都寻找）",
     "job": "auto_min_seconds"},
    {"key": "auto_lo_rel", "group": "auto", "label": "自动搜索下限", "type": "qrel", "default": -5,
     "default_from": "auto_cq.range_below", "default_sign": -1,
     "saved_as": {"key": "auto_range_rel", "index": 0}, "show_if": {"cq_mode": "auto"},
     "suggest": [{"value": -5, "label": "默认"}, {"value": -9, "label": "更清晰"}],
     "custom": {"min": 0, "max": 63},
     "help": "范围内都达不到目标时就用它。必须小于上限。",
     "cli": {"flag": "--auto-lo", "metavar": "N"},
     "cli_help": "自动寻找：最小试到哪一档（默认 预设-5，GPU HEVC 是 24）",
     "job": "auto_lo"},
    {"key": "auto_hi_rel", "group": "auto", "label": "自动搜索上限", "type": "qrel", "default": 7,
     "default_from": "auto_cq.range_above",
     "saved_as": {"key": "auto_range_rel", "index": 1}, "show_if": {"cq_mode": "auto"},
     "suggest": [{"value": 7, "label": "默认"}, {"value": 13, "label": "更省空间"}],
     "custom": {"min": 0, "max": 63},
     "help": "经常“撞上限”就可以调高。范围越宽，可能多试一次。",
     "cli": {"flag": "--auto-hi", "metavar": "N"},
     "cli_help": "自动寻找：最大试到哪一档（默认 预设+7，GPU HEVC 是 36）",
     "job": "auto_hi"},
    {"key": "full_check", "group": "auto", "label": "整片校验", "type": "choice", "default": True,
     "show_if": {"cq_mode": "auto"},
     "choices": [{"value": True, "label": "开", "help": "压完后逐帧测整片 VMAF，必要时降档重压"},
                 {"value": False, "label": "关", "help": "只看样片"}],
     "help": "压完后逐帧测整片 VMAF。有 1 秒内低分帧太多的地方，就把那里加作第 6 段样片，"
             "往下最多降 2 档找到达标的 CQ，再完整重压一次（只重压一次，不循环）。"
             "有 NVIDIA 显卡时用显卡解码，5 分钟 2.7K 大约 1.5 分钟。",
     "cli": {"flag": "--full-check", "off_flag": "--no-full-check", "switch": True},
     "cli_help": "自动寻找：压完后逐帧校验整片 VMAF，必要时降档重压（默认开；--no-full-check 关）",
     "job": "full_check"},
    {"key": "full_check_min_seconds", "group": "auto", "label": "整片校验长度", "type": "number", "default": 0.0,
     "default_from": "auto_cq.full_check_min_seconds", "show_if": {"cq_mode": "auto", "full_check": True},
     "suggest": [{"value": 0.0, "label": "0 — 都校验"}, {"value": 30.0, "label": "30 秒"},
                 {"value": 60.0, "label": "1 分钟"}, {"value": 120.0, "label": "2 分钟"},
                 {"value": 300.0, "label": "5 分钟"}],
     "custom": {"min": 0, "max": 3600, "unit": "秒"},
     "help": "更短的视频不做整片校验。切不出 5 段、用整片当样片的短片，寻找时已经按同样的规则检查，总是跳过。",
     "cli": {"flag": "--full-check-min-seconds", "metavar": "S"},
     "cli_help": "整片校验：短于这个长度的视频不校验（默认 0 = 都校验）",
     "job": "full_check_min_seconds"},
    {"key": "low_frame_vmaf", "group": "auto", "label": "低分帧", "type": "number", "default": 87.0,
     "default_from": "auto_cq.low_frame_vmaf", "show_if": {"cq_mode": "auto", "full_check": True},
     "suggest": [{"value": 85.0, "label": "85 — 更宽松"}, {"value": 87.0, "label": "87"},
                 {"value": 89.0, "label": "89 — 更严格"}],
     "custom": {"min": 50, "max": 100, "unit": ""},
     "help": "VMAF 低于这个分数的帧算低分帧。",
     "cli": {"flag": "--low-frame-vmaf", "metavar": "N"},
     "cli_help": "整片校验：VMAF 低于它的帧算低分帧（默认 87）",
     "job": "low_frame_vmaf"},
    {"key": "low_frame_share", "group": "auto", "label": "低分帧占比", "type": "number", "default": 0.3,
     "default_from": "auto_cq.low_frame_share", "show_if": {"cq_mode": "auto", "full_check": True},
     "suggest": [{"value": 0.2, "label": "20% — 更严格"}, {"value": 0.3, "label": "30%"},
                 {"value": 0.5, "label": "50% — 更宽松"}],
     "custom": {"min": 0.05, "max": 1, "unit": ""},
     "help": "任意 1 秒内低分帧占到这个比例，就降档重压。个别一两帧低分不算。",
     "cli": {"flag": "--low-frame-share", "metavar": "R"},
     "cli_help": "整片校验：任意 1 秒内低分帧占比达到它就降档重压（默认 0.3）",
     "job": "low_frame_share"},

    # ---------------------------------------------------------------- 高级
    {"key": "larger", "group": "advanced", "label": "压完比原文件大时", "type": "choice", "default": "copy",
     "default_from": "output.larger",
     "choices": [{"value": "copy", "label": "复制原片", "short": "复制原片",
                  "help": "不用压缩版，把原片原样放进输出（扩展名不变）"},
                 {"value": "keep", "label": "保留并警告", "short": "保留", "help": "保留压缩版"},
                 {"value": "discard", "label": "丢弃", "short": "丢弃",
                  "help": "删除压缩版，记下来以后不再压（原文件不动）"}],
     "cli": {"flag": "--larger", "always": True,
             "aliases": [{"flag": "--discard-larger", "value": "discard"},
                         {"flag": "--keep-larger", "value": "keep"}]},
     "cli_help": "压完不比原文件小时：copy = 改为复制原片（默认），keep = 保留并警告，discard = 删除并记下",
     "job": "larger"},
    {"key": "efficient", "group": "advanced", "label": "源已高效时", "type": "choice", "default": "copy",
     "default_from": "skip_efficient.enabled", "default_map": {"True": "copy", "False": "encode"},
     "choices": [{"value": "copy", "label": "复制原片", "short": "复制",
                  "help": "源已是低码率 HEVC / AV1（bpp 低于阈值）时不重压"},
                 {"value": "encode", "label": "照常压缩", "short": "照常压缩", "help": "一律重压"}],
     "help": "阈值在 settings.json 的 skip_efficient 里（HEVC 0.05、AV1 0.04）。快速测试只提示。",
     "cli": {"flag": "--efficient", "always": True},
     "cli_help": "源已是低 bpp 的 HEVC/AV1 时：copy = 直接复制原片（默认），encode = 照常压缩",
     "job": "efficient"},
    {"key": "verify", "group": "advanced", "label": "成品检查", "type": "choice", "default": True,
     "choices": [{"value": True, "label": "开", "short": "开", "help": "没通过的成品不会放进输出"},
                 {"value": False, "label": "关", "short": "关", "help": "只对比文件头，有问题只警告"}],
     "help": "每个文件压完后完整解码一遍，和原片对比帧数、时长、音画同步、尺寸、色彩等。没通过的移到 logs/failed/，"
             "改为复制原片（“压完比原文件大时”选了丢弃就不输出）。快速测试不做。原片本身是否损坏总是会查。",
     "cli": {"flag": "--verify", "off_flag": "--no-verify", "switch": True},
     "cli_help": "压完后完整解码成品并和原片对比，没通过就不用它（默认开；--no-verify 关）",
     "job": "verify"},
    {"key": "gopro_data", "group": "advanced", "label": "GoPro 陀螺仪和 GPS 数据", "type": "choice", "default": True,
     "choices": [{"value": True, "label": "保留", "short": "保留", "help": "原样复制到成品，以后还能用它做后期防抖"},
                 {"value": False, "label": "不保留", "short": "不保留", "help": "成品里没有陀螺仪和 GPS 数据，日志会警告"}],
     "help": "只对 GoPro 视频有用（数据轨 gpmd）。保留时每分钟约多 0.5 MiB。不想让别人看到 GPS 位置时，"
             "只选不保留还不够：元数据里可能另有拍摄地点。",
     "cli": {"flag": "--gopro-data", "off_flag": "--no-gopro-data", "switch": True},
     "cli_help": "保留 GoPro 的陀螺仪和 GPS 数据轨（默认；--no-gopro-data 不保留）",
     "job": "gopro_data"},
    {"key": "write_tag", "group": "advanced", "label": "写入处理标签", "type": "choice", "default": True,
     "choices": [{"value": True, "label": "开", "help": "在成品里写一行：版本、编码参数、CQ、记录编号"},
                 {"value": False, "label": "关", "help": "不写"}],
     "help": "只写进 vidpack 压出来的成品；复制的原片、不比原片小的成品、没通过检查的都不写。"
             "不含用户名、路径和原文件名。需要 ExifTool。",
     "cli": {"flag": "--tag", "off_flag": "--no-tag", "switch": True},
     "cli_help": "在成品的元数据里写一行处理信息（键名 vidpack；默认开；--no-tag 关）",
     "job": "write_tag"},
    {"key": "redo_changed", "group": "advanced", "label": "改了设置后已完成的文件", "type": "choice",
     "default": False,
     "choices": [{"value": False, "label": "跳过", "short": "跳过", "help": "已完成的文件不再压"},
                 {"value": True, "label": "重压", "short": "重压", "help": "当时的编码设置和现在不同的，重新压"}],
     "cli": {"flag": "--redo-changed", "switch": True},
     "cli_help": "已完成的文件如果当时用的编码设置不同，就重新压",
     "job": "redo_changed"},
    {"key": "input", "group": "advanced", "label": "输入文件夹", "type": "dir", "default": "",
     "must_exist": True, "empty_label": "{in_dir}（默认 input/）",
     "cli": {"positional": True, "metavar": "input"},
     "cli_help": "输入文件夹（递归扫描子文件夹）。不写 = 项目里的 input/，结果放进 output/",
     "job": "input_dir"},
    {"key": "output", "group": "advanced", "label": "输出文件夹", "type": "dir", "default": "",
     "must_exist": False, "empty_label": "{out_dir}（默认）",
     "help": "默认：input/ → output/；其他输入文件夹 → 它旁边的 <名>_vidpack",
     "cli": {"flag": "--output", "short": "-o"},
     "cli_help": "输出文件夹（默认：不写输入时是 output/，写了输入时是它旁边的 <名>_vidpack）",
     "job": "output_dir"},

    # ---------------------------------------------------------------- 预测
    {"key": "exact_predict", "group": "predict", "label": "精确预测", "type": "choice", "default": False,
     "show_if": {"predict_only": True},
     "choices": [{"value": False, "label": "关", "help": "只测样片，快；实际压缩时，整片校验可能再降 1～2 档"},
                 {"value": True, "label": "开", "help": "在临时文件夹完整编码一次，走整片校验和降档，得出最终 {q_word}"}],
     "help": "只影响会做整片校验的视频（24 秒以上）；更短的两种方式结果一样。",
     "cli": {"flag": "--exact-predict", "switch": True},
     "cli_help": "配合 --predict-only：在临时文件夹完整编码一次，走整片校验和降档，得出最终 CQ",
     "job": "exact_predict"},
    {"key": "force_predict", "group": "predict", "label": "重新预测", "type": "choice", "default": False,
     "remember": False, "show_if": {"predict_only": True},
     "choices": [{"value": False, "label": "关", "help": "文件、设置、FFmpeg 都没变的，沿用上次预测"},
                 {"value": True, "label": "开", "help": "全部重新测"}],
     "help": "不会记住，下次打开恢复为关。",
     "cli": {"flag": "--force-predict", "switch": True},
     "cli_help": "配合 --predict-only：已有一致的预测记录也重新测",
     "job": "force_predict"},

    # ---------------------------------------------------------------- not in the custom menu
    {"key": "predict_only", "group": None, "label": "预测 CQ（不压缩）", "type": "choice", "default": False,
     "menu": False, "remember": False,
     "choices": [{"value": False, "label": "关"}, {"value": True, "label": "开"}],
     "cli": {"flag": "--predict-only", "switch": True},
     "cli_help": "只预测每个视频该用的 CQ 和压完的大小，不压缩、不写输出文件夹；汇总表存到 logs/predictions/",
     "job": "predict_only"},
    {"key": "test_seconds", "group": None, "label": "快速测试", "type": "number", "default": 0, "int": True,
     "menu": False, "remember": False,
     "cli": {"flag": "--test-seconds", "metavar": "N"}, "cli_help": ">0：每个文件只压前 N 秒（不记入断点清单）",
     "job": "test_seconds"},
]

BY_KEY: Dict[str, Dict[str, Any]] = {o["key"]: o for o in OPTIONS}


# ====================================================================== conditions and text
def matches(cond: Optional[Dict[str, Any]], state: Dict[str, Any]) -> bool:
    for key, want in (cond or {}).items():
        neg = key.startswith("!")
        val = state.get(key.lstrip("!"))
        hit = (val in want) if isinstance(want, list) else (val == want and type(val) is type(want))
        if hit == neg:
            return False
    return True


def text(t: Any, state: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None) -> str:
    """Resolve a text field (see the module docstring) and fill its placeholders."""
    if isinstance(t, list):
        t = next((c.get("text", "") for c in t if matches(c.get("if"), state)), "")
    if isinstance(t, dict):
        t = t.get(str(state.get(t.get("by"))), "")
    t = "" if t is None else str(t)
    if ctx and "{" in t:
        try:
            return t.format(**ctx)
        except (KeyError, IndexError, ValueError):
            return t
    return t


def applies(opt: Dict[str, Any], state: Dict[str, Any]) -> bool:
    return matches(opt.get("show_if"), state)


def menu_options(group: str, state: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [o for o in OPTIONS if o.get("group") == group and o.get("menu", True) and applies(o, state)]


# ====================================================================== state
def _setting(settings: Dict[str, Any], path: str):
    cur: Any = settings
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def default_of(opt: Dict[str, Any], settings: Dict[str, Any]):
    d = copy.deepcopy(opt["default"])
    src = opt.get("default_from")
    if not src:
        return d
    v = _setting(settings, src)
    if v is None:
        return d
    cand = opt.get("default_map", {}).get(str(v), v)
    if "default_sign" in opt:
        cand = opt["default_sign"] * cand
    cand = coerce(opt, cand)
    return cand if valid(opt, cand) else d


def valid(opt: Dict[str, Any], v: Any) -> bool:
    t = opt["type"]
    if t == "choice":
        return any(v == c["value"] and type(v) is type(c["value"]) for c in opt["choices"])
    if t == "qoffset":
        return type(v) is int and opt["min"] <= v <= opt["max"]
    if t == "number":
        if v is None:
            return opt["default"] is None
        if opt.get("int") and type(v) is not int:
            return False
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return False
        c = opt.get("custom")
        lo, hi = (c["min"] * c.get("scale", 1), c["max"] * c.get("scale", 1)) if c else (0, float("inf"))
        return lo <= v <= hi or any(v == s["value"] for s in opt.get("suggest", []))
    if t == "qrel":
        return type(v) is int
    if t == "dir":
        return isinstance(v, str)
    return False


def coerce(opt: Dict[str, Any], v: Any) -> Any:
    """Bring a value from JSON / the menu to the option's type (int vs float). 38.5 is not made a whole number."""
    if opt["type"] in ("number", "qrel") and isinstance(v, (int, float)) and not isinstance(v, bool):
        whole = opt["type"] == "qrel" or opt.get("int")
        return (int(v) if v == int(v) else v) if whole else float(v)
    return v


def _older(opt: Dict[str, Any], saved: Dict[str, Any]) -> Any:
    """The value as an older version remembered it (saved_as), or None."""
    old = opt.get("saved_as")
    if not old or old["key"] not in saved:
        return None
    v = saved[old["key"]]
    if "map" in old:
        return old["map"].get(str(v))
    return v[old["index"]] if isinstance(v, list) and len(v) == 2 else None


def defaults(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Every option at its default (settings.json decides where an option says default_from)."""
    return {o["key"]: default_of(o, settings) for o in OPTIONS}


def load_state(settings: Dict[str, Any], problems: Optional[List[str]] = None) -> Dict[str, Any]:
    """Defaults, overlaid with the remembered choices that are still valid.
    Each invalid saved value is reset to its default and described in `problems`."""
    state = defaults(settings)
    saved = settings.get("menu", {}) or {}
    for o in OPTIONS:
        key = next((k for k in [o["key"], *o.get("old_keys", [])] if k in saved), None)  # old_keys: renamed
        if o.get("remember", True) and key is not None:
            v = coerce(o, saved[key])
            if valid(o, v):
                state[o["key"]] = v
            elif problems is not None:
                problems.append(f"{o['label']}：保存的值 {saved[key]!r} 无效，已恢复默认（{_plain(o, state)}）")
        elif o.get("remember", True) and valid(o, _older(o, saved)) and _older(o, saved) is not None:
            state[o["key"]] = _older(o, saved)
    return state


def _plain(o: Dict[str, Any], state: Dict[str, Any]) -> str:
    """A value as short text without presets (used in messages)."""
    v = state[o["key"]]
    c = choice_of(o, v)
    if c:
        return text(c["label"], state)
    if o["type"] == "qoffset":
        return f"{v:+d}"
    if o["type"] == "dir":
        return v or "默认文件夹"
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)


def remembered(state: Dict[str, Any]) -> Dict[str, Any]:
    """What goes into settings.local.json "menu"."""
    return {o["key"]: state[o["key"]] for o in OPTIONS if o.get("remember", True)}


def effective(state: Dict[str, Any]) -> Dict[str, Any]:
    """What a run actually uses: quick test turns the off_in_test options off."""
    st = dict(state)
    if st.get("test_seconds"):
        for o in OPTIONS:
            off = o.get("off_in_test")
            if off is True or off and st[o["key"]] in off:
                st[o["key"]] = copy.deepcopy(o["default"])
    return st


# ====================================================================== display context
def preset_of(state: Dict[str, Any], presets: Dict[str, Any]) -> Dict[str, Any]:
    return presets.get("presets", {}).get(f"{state['codec']}-{state['mode']}", {})


def absolute(state: Dict[str, Any], presets: Dict[str, Any], rel: int) -> int:
    """A qrel value as the CQ / CRF it stands for with the chosen encoder."""
    return preset_of(state, presets).get("quality", 29) + rel


def choice_of(opt: Dict[str, Any], value: Any) -> Optional[Dict[str, Any]]:
    return next((c for c in opt.get("choices", []) if c["value"] == value and type(c["value"]) is type(value)),
                None)


def context(state: Dict[str, Any], presets: Dict[str, Any], dirs: Tuple[Any, Any] = ("", "")) -> Dict[str, Any]:
    """Placeholder values for every text template."""
    p = preset_of(state, presets)
    base, bonus = p.get("quality", 0), p.get("bonus_422", 0)
    off = state.get("quality_offset", 0)
    mins = state.get("auto_min_seconds", 0) / 60
    auto_min = "所有长度" if mins <= 0 else f"≥ {mins * 60:g} 秒" if mins < 1 else f"≥ {mins:g} 分钟"
    ctx: Dict[str, Any] = {
        "q_word": "CQ" if state["mode"] == "gpu" else "CRF",
        "base": base, "offset": off, "actual": base + off, "bonus": bonus,
        "q422": f"（4:2:2 素材 {base + off + bonus}）" if bonus and state.get("chroma", "420") == "420" else "",
        "lo": absolute(state, presets, state["auto_lo_rel"]), "hi": absolute(state, presets, state["auto_hi_rel"]),
        "cal_lo": absolute(state, presets, BY_KEY["auto_lo_rel"]["default"]),
        "cal_hi": absolute(state, presets, BY_KEY["auto_hi_rel"]["default"]),
        "manual": "（还没有填）" if state.get("manual_cq") is None else state["manual_cq"],
        "target_mean": state.get("target_mean", 0), "target_p5": state.get("target_p5", 0),
        "auto_min": auto_min,
        "in_dir": str(dirs[0]), "out_dir": str(dirs[1]),
    }
    for key in ("mode", "codec", "aq", "larger", "efficient", "redo_changed"):
        c = choice_of(BY_KEY[key], state.get(key))
        name = {"redo_changed": "redo"}.get(key, key)
        ctx[f"{name}_short"] = text(c.get("short", c["label"]), state) if c else ""
    return ctx


def value_text(opt: Dict[str, Any], state: Dict[str, Any], ctx: Dict[str, Any], with_notes: bool = True) -> str:
    """The current value as shown in a menu row / GUI label."""
    v, t = state[opt["key"]], opt["type"]
    if opt.get("summary"):
        s = text(opt["summary"], state, ctx)
    elif t == "choice":
        c = choice_of(opt, v)
        s = text(c["label"], state, ctx) if c else str(v)
    elif t == "qoffset":
        s = f"{v:+d}"
    elif v is None:
        s = opt.get("empty", "")
    elif t == "number":
        sug = next((x for x in opt.get("suggest", []) if x["value"] == v), None)
        if sug:
            s = text(sug["label"], state, ctx).split(" — ")[0]
        else:
            c = opt.get("custom") or {}
            s = f"{v / c.get('scale', 1):g} {c.get('unit', '')}".strip()
    elif t == "qrel":
        s = f"{ctx['q_word']} {ctx['base'] + v}"
    elif t == "dir":
        s = v or text(opt.get("empty_label", "默认"), state, ctx)
    else:
        s = str(v)
    if with_notes:
        notes = [text(n["text"], state, ctx) for n in opt.get("notes", []) if matches(n.get("if"), state)]
        if notes:
            s += "（" + "；".join(notes) + "）"
    return s


def choices_for(opt: Dict[str, Any], state: Dict[str, Any], ctx: Dict[str, Any]) -> List[Dict[str, Any]]:
    """[{"value", "label", "help"}] for a choice-like option, texts resolved. qrel values are relative."""
    t = opt["type"]
    out: List[Dict[str, Any]] = []
    if t == "choice":
        for c in opt["choices"]:
            out.append({"value": c["value"], "label": text(c["label"], state, ctx),
                        "help": text(c.get("help", ""), state, ctx)})
    elif t == "qoffset":
        for v in range(opt["min"], opt["max"] + 1):
            out.append({"value": v, "label": text(opt["choice_label"], state, dict(ctx, value=v, q=ctx["base"] + v)),
                        "help": opt.get("choice_help", {}).get(str(v), "")})
    elif t == "number":
        for s in opt.get("suggest", []):
            lab, _, hlp = text(s["label"], state, ctx).partition(" — ")
            out.append({"value": s["value"], "label": lab, "help": hlp})
    elif t == "qrel":
        for s in opt.get("suggest", []):
            out.append({"value": s["value"], "label": f"{ctx['q_word']} {ctx['base'] + s['value']}",
                        "help": text(s["label"], state, ctx)})
    return out


def describe(state: Dict[str, Any], presets: Dict[str, Any], dirs=("", "")) -> str:
    return text(SUMMARY, state, context(state, presets, dirs))


# ====================================================================== command line
def add_arguments(ap) -> None:
    """Add every option with a "cli" entry to an argparse parser. dest = the option key."""
    for o in OPTIONS:
        cli = o.get("cli")
        if not cli:
            continue
        h, t = o.get("cli_help", text(o.get("help", ""), {})), o["type"]
        if cli.get("positional"):
            ap.add_argument(o["key"], nargs="?", metavar=cli.get("metavar", o["key"]), help=h)
            continue
        flags = ([cli["short"]] if cli.get("short") else []) + [cli["flag"], *cli.get("old_flags", [])]
        kw: Dict[str, Any] = {"dest": o["key"], "help": h}
        if cli.get("metavar"):
            kw["metavar"] = cli["metavar"]
        if cli.get("switch"):
            ap.add_argument(*flags, action="store_true", default=o["default"], **kw)
            if cli.get("off_flag"):
                ap.add_argument(cli["off_flag"], dest=o["key"], action="store_false", help=f"关掉 {cli['flag']}")
        elif t == "choice":
            ap.add_argument(*flags, choices=[str(c["value"]) for c in o["choices"]] + cli.get("more_choices", []),
                            default=_cli_default(o), **kw)
        elif t in ("qoffset", "qrel") or (t == "number" and o.get("int")):
            ap.add_argument(*flags, type=int, default=_cli_default(o), **kw)
        elif t == "number":
            ap.add_argument(*flags, type=float, default=_cli_default(o), **kw)
        else:
            ap.add_argument(*flags, default=None, **kw)
        for a in cli.get("aliases", []):
            ap.add_argument(a["flag"], dest=o["key"], action="store_const", const=a["value"],
                            help=f"同 {cli['flag']} {a['value']}")


def _cli_default(o: Dict[str, Any]):
    """Options whose default lives in settings.json stay None so the engine reads settings."""
    return None if o.get("default_from") else o["default"]


def parse_range(text_: Any) -> Optional[Tuple[int, int]]:
    if not text_:
        return None
    try:
        lo, hi = (int(x) for x in str(text_).replace("~", "-").replace("～", "-").split("-", 1))
    except ValueError:
        raise ValueError(f"范围格式应为 LO-HI，例如 24-36，现在是 {text_}")
    return (min(lo, hi), max(lo, hi))


def job_kwargs(args) -> Dict[str, Any]:
    """Parsed arguments -> JobOptions keyword arguments."""
    kw: Dict[str, Any] = {}
    for o in OPTIONS:
        if not o.get("job"):
            continue
        v = getattr(args, o["key"], None)
        if o["type"] == "dir":
            v = Path(v) if v else None
        elif o["key"] == "test_seconds":
            v = max(0, v or 0)
        kw[o["job"]] = v
    return kw


def to_argv(state: Dict[str, Any], presets: Dict[str, Any]) -> List[str]:
    """State -> the same arguments `py -3 -m vidpack` takes (quick test: AQ / auto CQ off)."""
    st = effective(state)
    argv: List[str] = []
    for o in OPTIONS:
        cli = o.get("cli")
        if not cli or not applies(o, st):
            continue
        v, t = st[o["key"]], o["type"]
        if cli.get("positional"):
            if v:
                argv.insert(0, v)
        elif t == "dir":
            if v:
                argv += [cli["flag"], v]
        elif cli.get("switch"):
            if v and not o["default"]:
                argv.append(cli["flag"])
            elif not v and cli.get("off_flag"):
                argv.append(cli["off_flag"])
        elif t == "qoffset":
            if v:
                argv.append(f"{cli['flag']}={v:+d}")
        elif v is None:                         # nothing entered yet: the engine says what is missing
            continue
        elif t == "qrel":
            argv += [cli["flag"], str(absolute(st, presets, v))]
        elif cli.get("always") or o.get("default_from") or v != o["default"]:
            argv += [cli["flag"], f"{v:g}" if isinstance(v, float) else str(v)]
    return argv


def command_line(argv: Iterable[str]) -> str:
    return "py -3 -m vidpack " + subprocess.list2cmdline(list(argv))
