"""Batch pipeline: scan -> probe -> classify -> name -> encode -> metadata -> verify -> report."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .. import __version__, verify
from . import backends, compare, metadata, quality, project_info
from . import tag as tagging
from .classify import Classification, classify
from .config import default_paths, load_presets, load_settings, logs_dir
from .events import (ERROR, WARNING, ST_CANCELLED, ST_CHECK, ST_FAILED, ST_LARGER, ST_OK, ST_SKIPPED, BatchFinished,
                     BatchPlanned, BatchSummary, CancelToken, Event, FileFinished, FileProgress, FileResult, FileStarted,
                     LogEvent, Reporter)
from .exiftool import ExifTool
from .filters import FilterChain
from .history import BOTTOM, MODE_DEFAULT, MODE_EXACT, TOP, ErrorLogSink, History, class_key, gpu_info, iso_band, read_iso, res_class
from .identity import SEARCH_VERSION, fingerprint, settings_hash
from .manifest import CHECK_FAILED, DISCARDED_LARGER, DONE, FAILED, FOLDER as LISTS_DIR, Manifest
from .naming import (CMP, CaptureTime, capture_time, core, dedupe, made_by_ffmpeg, name_time, orientation,
                     render_name, size_mark, without_cmp)
from .probe import MediaInfo, ProbeError, probe_file, to_float
from .tools import NO_WINDOW, Tools, find_tools, run as run_tool, Cancelled

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".m4v", ".avi", ".mts", ".m2ts", ".mxf", ".wmv", ".webm", ".3gp"}
CONTAINER_FORMAT = {"mp4": "mp4", "mov": "mov"}
FAILED_DIR = "failed"                  # in logs/: outputs that failed their check


CQ_MODES = ("preset", "auto", "manual")
LARGER_BELOW = 20                      # by hand below this CQ: the result may well be larger than the original


@dataclass
class Tag:
    """The processing tag of the output being made (core/tag.py)."""
    id: Optional[str] = None             # None: this output gets no tag
    written: bool = False
    problem: str = ""


class SourceProblem(RuntimeError):
    """The original is damaged, or changed while it was being used: no output, and no copy of it either."""


@dataclass
class JobOptions:
    input_dir: Optional[Path] = None      # None = settings paths.default_input (input/)
    output_dir: Optional[Path] = None     # None = input/ -> output/, a given folder -> <name>_vidpack beside it
    mode: str = "gpu"                    # gpu | cpu
    codec: str = "hevc"                  # hevc | av1
    chroma: str = "420"                  # 420 | 422 | 444; a file never gets more than its original has
    quality_offset: int = 0
    test_seconds: int = 0
    larger: Optional[str] = None          # output not smaller: copy (the source) | keep | discard; None = settings
    efficient: Optional[str] = None       # source already efficient HEVC/AV1: copy | encode; None = settings
    redo_changed: bool = False
    force_type: Optional[str] = None      # label for every file: None / auto = as detected, LOG, SDR ...
    dry_run: bool = False
    aq: bool = False                      # GPU: spatial+temporal AQ; CPU: stronger AQ. Off in test mode.
    cq_mode: str = "preset"               # preset | auto (search the CQ per video, off in test mode) | manual
    auto_cq: bool = False                 # another way to say cq_mode = auto
    manual_cq: Optional[int] = None       # manual: this CQ / CRF for every file; given alone it means manual
    measure_vmaf: bool = False            # manual: measure the finished file once, only for the record
    target_mean: Optional[float] = None   # None = settings auto_cq.*
    target_p5: Optional[float] = None
    auto_min_seconds: Optional[float] = None
    full_check: bool = True               # after an auto CQ encode: whole-file VMAF, step down when needed
    full_check_min_seconds: Optional[float] = None   # None = settings auto_cq.*
    low_frame_vmaf: Optional[float] = None
    low_frame_share: Optional[float] = None
    auto_lo: Optional[int] = None         # range of the search; None = preset quality - range_below
    auto_hi: Optional[int] = None         # ... + range_above
    auto_range: Optional[Tuple[int, int]] = None   # both at once
    predict_only: bool = False            # only find the CQ, write no output (core/predict.py)
    exact_predict: bool = False           # prediction: also the whole-file check on a temporary encode
    force_predict: bool = False           # prediction: measure again even when an earlier one still fits
    verify: bool = True                   # decode every finished file completely and compare it with the original

    gopro_data: bool = True               # keep the data track of GoPro videos (gyroscope, GPS)
    write_tag: bool = True                # one line in the metadata of the finished file: how it was made (core/tag.py)

    def __post_init__(self):
        if self.cq_mode not in CQ_MODES:
            raise ValueError(f"CQ 模式只能是 {' / '.join(CQ_MODES)}，现在是 {self.cq_mode}")
        if self.auto_cq and self.cq_mode == "preset":
            self.cq_mode = "auto"
        if self.manual_cq is not None:
            if self.cq_mode == "auto":
                raise ValueError("自动寻找和手动指定 CQ 不能同时用")
            self.cq_mode = "manual"
        self.auto_cq = self.cq_mode == "auto"


@dataclass
class Prediction:
    """An earlier prediction of the same file with the same settings and FFmpeg."""
    q: int
    reached: bool
    exact: bool
    made_at: str
    limit: str
    est_bytes: int
    segments: List[quality.Segment]        # the regular samples (no 校验点)
    trials: List[quality.Trial]            # the search trials, regular samples only


@dataclass
class Item:
    src: Path
    rel: str
    stat: os.stat_result
    info: Optional[MediaInfo] = None
    cls: Optional[Classification] = None
    when: Optional[CaptureTime] = None
    out_rel: str = ""                    # relative to output dir, posix, with extension
    prev: Optional[dict] = None          # previous manifest entry for this source
    result: Optional[FileResult] = None  # set when the item is already decided (skip / probe error)
    quality: int = 0                     # preset quality + 4:2:2 bonus + offset
    bonus: int = 0
    out_chroma: str = "420"              # what the output will have
    gyro_kept: bool = False              # the GoPro data track is in the output
    encoder_label: str = ""              # e.g. "NVENC HEVC CQ 29"
    q_plan: str = "preset"               # preset | auto | short | hdr | manual | copy
    window: Optional[Tuple[int, int]] = None   # auto: search this span first (history median +-2)
    window_note: str = ""
    iso: Optional[int] = None
    class_key: str = ""
    bpp: Optional[float] = None          # source bits per pixel per frame
    efficient: str = ""                  # "源已高效" reason when the source would be copied as is
    odd: str = ""                        # reason when the width or height is odd: cannot be encoded unchanged
    pred: Optional[Prediction] = None    # auto: use this earlier prediction instead of searching
    fingerprint: Optional[str] = None    # see core/identity.py
    settings_hash: str = ""
    decoded: Optional[verify.Decoded] = None   # the original, decoded completely (before the encode)
    tag: "Tag" = field(default_factory=lambda: Tag())

    @property
    def copy_reason(self) -> str:
        """Why the original is copied instead of encoded."""
        return self.odd or self.efficient


@dataclass
class Plan:
    """What a run would do, before anything is encoded. BatchRunner.plan() makes it,
    a shell may show it, and BatchRunner.run(plan) carries it out."""
    in_dir: Path
    out_dir: Path
    backend_label: str
    preset_key: str
    total: int
    items: List[Item]
    manifest: Optional[Manifest]          # None for a prediction: it does not look at the output folder
    messages: List[LogEvent] = field(default_factory=list)   # warnings / errors raised while planning

    @property
    def to_encode(self) -> List[Item]:
        return [it for it in self.items if it.result is None]

    @property
    def skipped(self) -> List[Item]:
        return [it for it in self.items if it.result is not None and it.result.status == ST_SKIPPED]

    @property
    def failed(self) -> List[Item]:
        return [it for it in self.items if it.result is not None and it.result.status == ST_FAILED]


def default_output_dir(input_dir: Path, settings: Dict) -> Path:
    suffix = settings.get("output", {}).get("folder_suffix", "_vidpack")
    return input_dir.parent / f"{input_dir.name}{suffix}"


def scan(input_dir: Path, exclude: Optional[Path] = None) -> List[Path]:
    """All videos under input_dir (recursive), sorted by relative path. Skips the output folder."""
    out: List[Path] = []
    for root, dirs, files in os.walk(input_dir):
        rp = Path(root)
        dirs[:] = sorted(d for d in dirs
                         if not d.startswith(".") and not (exclude and same_folder(rp / d, exclude)))
        for f in files:
            p = rp / f
            if p.suffix.lower() in VIDEO_EXTS and ".partial." not in f.lower() and not f.startswith("._"):
                out.append(p)
    return sorted(out, key=lambda p: str(p.relative_to(input_dir)).lower())


def same_folder(a: Path, b: Path) -> bool:
    """The same folder on the disk, however the paths are written (junction, network path, drive letter ...)."""
    try:
        return os.path.samefile(a, b)
    except OSError:                         # one of them does not exist (yet)
        return a.resolve() == b.resolve()


def _identity(path: Path) -> Tuple[int, int, int, int]:
    st = os.stat(path)
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _rename_new(src: Path, dst: Path):
    """Rename, but never over an existing file (FileExistsError)."""
    if os.name == "nt":
        os.rename(src, dst)                 # Windows refuses by itself
    else:
        os.link(src, dst)
        os.unlink(src)


def _fmt_mb(n: int) -> str:
    """Every size shown or logged is in MiB / GiB (1024-based), labelled as such."""
    return f"{n / 2**20:,.1f} MiB"


def _fmt_gb(n: int) -> str:
    return f"{n / 2**30:.2f} GiB" if abs(n) >= 2**30 else _fmt_mb(n)


LARGER_CHOICES = ("copy", "keep", "discard")
EFFICIENT_CHOICES = ("copy", "encode")


def larger_default(settings: Dict[str, Any]) -> str:
    """settings.json output.larger; the older output.discard_larger: true still means discard."""
    out = settings.get("output", {})
    if out.get("larger"):
        return str(out["larger"])
    return "discard" if out.get("discard_larger") else "copy"


def source_bpp(info: MediaInfo) -> Optional[float]:
    """Average bits per pixel per frame: video bit rate / width / height / fps.
    Uses the video stream's bit rate, the container's when the stream has none."""
    v = info.video
    rate = to_float(v.get("bit_rate")) or float(info.bit_rate or 0)
    w, h, fps = to_float(v.get("width")), to_float(v.get("height")), info.fps
    if not (rate and w and h and fps):
        return None
    return rate / (w * h * fps)


def quality_plan(copy: bool, auto_on: bool, hdr_type: str, base: str, duration: float,
                 min_seconds: float) -> str:
    """copy | hdr | short | auto | preset. HDR (HLG / PQ / Dolby Vision) always uses the preset."""
    if copy:
        return "copy"
    if not auto_on:
        return "preset"
    if hdr_type in ("HDR", "HLG") or base in ("HDR", "HLG"):
        return "hdr"
    if duration < min_seconds:
        return "short"
    return "auto"


def _fmt_mmss_ms(sec: float) -> str:
    m, s = divmod(max(0.0, sec), 60)
    return f"{int(m)}:{s:06.3f}"


def _worst_text(worst) -> Optional[str]:
    """[(source second, score), ...] -> "84.51@2:46.116, 85.04@0:44.077"."""
    return ", ".join(f"{v:.2f}@{_fmt_mmss_ms(t)}" for t, v in worst) if worst else None


def _fmt_mmss(sec: float) -> str:
    s = int(sec)
    return f"{s // 60}:{s % 60:02d}"


def _fmt_time(sec: float) -> str:
    s = int(sec)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


class BatchRunner:
    def __init__(self, options: JobOptions, settings: Optional[Dict] = None, presets: Optional[Dict] = None,
                 tools: Optional[Tools] = None, reporter: Optional[Reporter] = None,
                 cancel: Optional[CancelToken] = None, filters: Optional[FilterChain] = None):
        self.opt = options
        self.settings = settings or load_settings()
        self.presets = presets or load_presets()
        self.tools = tools or find_tools(self.settings)
        self.rep = reporter or Reporter()
        self.cancel = cancel or CancelToken()
        self.filters = filters or FilterChain()
        self.et = ExifTool(self.tools.exiftool)
        self.history = History(logs_dir(self.settings))
        self._chosen_qs = None      # history q values per (class, preset), read once per run
        out_cfg = self.settings.get("output", {})
        self.container = out_cfg.get("container", "mp4").lower()
        if self.container not in CONTAINER_FORMAT:
            raise ValueError(f"settings.json output.container 只能是 mp4 或 mov，现在是 {self.container}")
        self.larger = options.larger or larger_default(self.settings)
        if self.larger not in LARGER_CHOICES:
            raise ValueError(f"压完更大时的处理只能是 {' / '.join(LARGER_CHOICES)}，现在是 {self.larger}")
        eff_cfg = self.settings.get("skip_efficient", {})
        self.efficient_mode = options.efficient or ("copy" if eff_cfg.get("enabled", True) else "encode")
        if self.efficient_mode not in EFFICIENT_CHOICES:
            raise ValueError(f"源已高效时的处理只能是 {' / '.join(EFFICIENT_CHOICES)}，现在是 {self.efficient_mode}")
        if options.chroma not in backends.CHROMAS:
            raise ValueError(f"色度抽样只能是 {' / '.join(backends.CHROMAS)}，现在是 {options.chroma}")
        self._proc: Optional[subprocess.Popen] = None
        self._partial: Optional[Path] = None    # the .partial file made by this run, nobody else's
        self._own: Dict[Path, Tuple] = {}       # finished files of this run, to recognise them

    # ------------------------------------------------------------------ run
    def _resolve_dirs(self) -> Tuple[Path, Path]:
        opt = self.opt
        def_in, def_out = default_paths(self.settings)
        if opt.input_dir:
            in_dir = Path(opt.input_dir).resolve()
            fallback_out = default_output_dir(in_dir, self.settings)
        else:
            in_dir = def_in.resolve()
            fallback_out = def_out.resolve()
            in_dir.mkdir(parents=True, exist_ok=True)
        if not in_dir.is_dir():
            raise FileNotFoundError(f"输入文件夹不存在：{in_dir}")
        out_dir = Path(opt.output_dir).resolve() if opt.output_dir else fallback_out
        if same_folder(out_dir, in_dir):
            raise ValueError("输出文件夹不能和输入文件夹相同")
        return in_dir, out_dir

    def plan(self) -> Plan:
        """Scan, probe, classify and name everything without encoding or writing anything.
        Warnings raised on the way are kept in Plan.messages (and also emitted as usual)."""
        in_dir, out_dir = self._resolve_dirs()
        self.in_dir, self.out_dir = in_dir, out_dir
        collected: List[LogEvent] = []

        def grab(ev: Event):
            if isinstance(ev, LogEvent) and ev.level in (WARNING, ERROR):
                collected.append(ev)
        self.rep.subscribe(grab)
        try:
            plan = self._make_plan(in_dir, out_dir)
        finally:
            self.rep.unsubscribe(grab)
        plan.messages = collected
        return plan

    def run(self, plan: Optional[Plan] = None) -> BatchSummary:
        """Carry out a plan from plan(), or plan and run in one go."""
        opt = self.opt
        start = monotonic()
        if plan is not None:
            in_dir, out_dir = plan.in_dir, plan.out_dir
        else:
            in_dir, out_dir = self._resolve_dirs()
        self.in_dir, self.out_dir = in_dir, out_dir

        sink = None
        if not opt.dry_run:
            out_dir.mkdir(parents=True, exist_ok=True)
            if same_folder(out_dir, in_dir):          # again: it may not have existed before
                raise ValueError("输出文件夹不能和输入文件夹相同")
            sink = ErrorLogSink(self.history.err_path)      # warnings / errors -> logs/vidpack_errors.log
            self.rep.subscribe(sink)
        try:
            summary = self._run(in_dir, out_dir, plan)
        finally:
            if sink:
                self.rep.unsubscribe(sink)
        summary.seconds = monotonic() - start
        return summary

    # ------------------------------------------------------------------ quality decisions
    def _setup_quality(self, rep):
        opt, base = self.opt, self.preset["quality"]
        if opt.test_seconds and (opt.aq or opt.auto_cq):
            rep.info("快速测试不用 AQ 和自动寻找 CQ，已关闭。")
        self.aq_on = opt.aq and not opt.test_seconds
        self.auto_on = opt.auto_cq and not opt.test_seconds
        self.manual_q = opt.manual_cq if opt.cq_mode == "manual" else None
        self.v_template = list(self.preset["args"])
        if self.aq_on:
            self.v_template, warn = backends.apply_aq(self.tools, self.v_template)
            if warn:
                rep.warning("AQ：" + warn)
        self.aq_applied = self.v_template != list(self.preset["args"])
        self._need_chroma(opt.chroma)
        ac = self.settings.get("auto_cq", {})
        m = re.search(r"(\S+)\s*\{q\}", self.preset["label"])
        self.q_word = m.group(1) if m else "Q"                 # "CQ" or "CRF"
        lo, hi = self._cq_range(base - int(ac.get("range_below", 5)), base + int(ac.get("range_above", 7)))
        self.auto_cfg = {
            "target_mean": float(opt.target_mean if opt.target_mean is not None else ac.get("target_mean", 93)),
            "target_p5": float(opt.target_p5 if opt.target_p5 is not None else ac.get("target_p5", 90)),
            "pct": float(ac.get("low_percentile", 5)),
            "min_seconds": float(opt.auto_min_seconds if opt.auto_min_seconds is not None
                                 else ac.get("min_duration_seconds", 0)),
            "cq_mode": opt.cq_mode, "manual_cq": self.manual_q, "lo": lo, "hi": hi,
            "seg": float(ac.get("segment_seconds", 4)),
            "scale": int(ac.get("vmaf_scale_height", 1080)) or None, "model": ac.get("vmaf_model", "vmaf_v0.6.1"),
            "eye_below": float(ac.get("eye_check_below", 85)),
            "full_check": bool(opt.full_check),
            "full_min": float(opt.full_check_min_seconds if opt.full_check_min_seconds is not None
                              else ac.get("full_check_min_seconds", 0)),
            "low_vmaf": float(opt.low_frame_vmaf if opt.low_frame_vmaf is not None else ac.get("low_frame_vmaf", 87)),
            "low_share": float(opt.low_frame_share if opt.low_frame_share is not None
                               else ac.get("low_frame_share", 0.3)),
            "low_window": float(ac.get("low_frame_window_seconds", 1.0)),
            "max_down": max(0, int(ac.get("max_step_down", 2))),
        }
        c = self.auto_cfg
        q_text = f"q{base}{opt.quality_offset:+d}" if self.manual_q is None else f"manual q{self.manual_q}"
        self.settings_key = (f"{self.preset_key} {q_text}" + (" aq" if self.aq_applied else "")
                             + (f" {opt.chroma}" if opt.chroma != "420" else "")
                             + (f" auto{c['target_mean']:g}/{c['target_p5']:g}@{c['lo']}-{c['hi']}"
                                if self.auto_on else ""))
        self.enc_name = self.preset["label"].replace("{q}", "").replace(self.q_word, "").strip() \
            + (" +AQ" if self.aq_applied else "")

    def _cq_range(self, lo0: int, hi0: int) -> Tuple[int, int]:
        """The range of the search (lo0..hi0 unless chosen otherwise). Refuses values the encoder does not
        take, and says once when they lie outside lo0..hi0, the range everything was measured in."""
        opt, w = self.opt, self.q_word
        legal_lo, legal_hi = backends.legal_q(self.v_template)
        legal = f"这个编码器的 {w} 只能是 {legal_lo}～{legal_hi} 的整数"
        lo0, hi0 = max(lo0, legal_lo), min(hi0, legal_hi)
        both = opt.auto_range or (lo0, hi0)
        lo = both[0] if opt.auto_lo is None else opt.auto_lo
        hi = both[1] if opt.auto_hi is None else opt.auto_hi
        outside = f"超出校准范围（{lo0}～{hi0}），画质和体积没有实测过，请自己确认"
        if opt.cq_mode == "manual":
            q = self.manual_q
            if q is None:
                raise ValueError(f"CQ 模式选了手动指定，但没有填 {w}")
            if type(q) is not int or not legal_lo <= q <= legal_hi:
                raise ValueError(f"{legal}，手动指定的是 {q}")
            if not lo0 <= q <= hi0:
                self.rep.warning(f"手动 {w} {q} {outside}"
                                 + (f"。低于 {LARGER_BELOW}，成品可能比原片还大" if q < LARGER_BELOW else ""))
        elif self.auto_on:
            if not (legal_lo <= lo <= legal_hi and legal_lo <= hi <= legal_hi):
                raise ValueError(f"{legal}，自动搜索范围是 {lo}～{hi}")
            if lo >= hi:
                raise ValueError(f"自动搜索下限要小于上限，现在是 {lo} 和 {hi}")
            if lo < lo0 or hi > hi0:
                self.rep.warning(f"自动搜索范围 {lo}～{hi} {outside}")
        return lo, hi

    def limit_hit(self, q: Optional[int]) -> Optional[str]:
        """Did the search end on a limit of its range? Then the best value may lie beyond it."""
        c = self.auto_cfg
        return TOP if q == c["hi"] else BOTTOM if q == c["lo"] else None

    def _need_chroma(self, chroma: str):
        """Stop before anything is encoded when the encoder cannot make this chroma."""
        why = backends.chroma_problem(self.tools, self.v_template, chroma)
        if why:
            raise ValueError(f"色度抽样：{why}")

    def template(self, it: Item) -> List[str]:
        """The encoder arguments for this file ({q} and {gop} still to be filled in)."""
        return backends.chroma_args(self.v_template, it.out_chroma)

    def _label(self, q: int) -> str:
        return f"{self.enc_name} {self.q_word} {q}"

    def min_text(self) -> str:
        """Which lengths are searched, as text."""
        m = self.auto_cfg["min_seconds"]
        return "所有长度的 SDR 视频" if m <= 0 else f"≥ {m:g} 秒的 SDR 视频"

    def _plan_quality(self, it: Item):
        """Decide per file: preset quality, or an automatic search (and from where to start it)."""
        info, cls, c = it.info, it.cls, self.auto_cfg
        v = info.video
        it.iso = read_iso(info.exif)
        it.class_key = class_key(cls.device_name or cls.device_code, it.iso, int(v.get("width") or 0),
                                 int(v.get("height") or 0), info.fps, cls.type, cls.chroma)
        it.q_plan = "preset"
        it.bpp = source_bpp(info)
        it.efficient = self._efficient(info, it.bpp)
        w, h = int(v.get("width") or 0), int(v.get("height") or 0)
        if w % 2 or h % 2:
            it.odd = f"宽高是奇数（{w}x{h}），压缩会改变画面尺寸"
        it.q_plan = quality_plan(bool(it.copy_reason and not self.opt.test_seconds), self.auto_on,
                                 "HDR" if cls.hdr else cls.auto_type, cls.base, info.duration, c["min_seconds"])
        if it.q_plan == "preset" and self.manual_q is not None:
            it.q_plan = "manual"
        if it.q_plan == "auto":
            if self._chosen_qs is None:
                try:
                    self._chosen_qs = self.history.chosen_qs(c["target_mean"], c["target_p5"])
                except Exception as e:          # sqlite3.Error: a damaged or locked database
                    self._chosen_qs = {}
                    self.rep.warning(f"读取历史记录失败，这次不参考以前的结果：{e}")
            qs = self._chosen_qs.get((it.class_key, self.preset_key), [])
            it.window = quality.history_window(qs, c["lo"], c["hi"])
            if it.window:
                it.window_note = (f"同类 {len(qs)} 条记录 {self.q_word} {min(qs)}～{max(qs)}，"
                                  f"从 {quality.start_q(c['lo'], c['hi'], it.window)} 开始")
            it.pred = self._find_prediction(it)
        it.encoder_label = {"auto": f"{self.enc_name} 自动", "copy": "直接复制"}.get(it.q_plan) \
            or self._label(it.quality)

    def _identify(self, it: Item):
        """Fill in the file fingerprint and the settings hash (once)."""
        if it.fingerprint is None:
            it.fingerprint = fingerprint(it.src, it.stat.st_size, it.stat.st_mtime_ns)
        if not it.settings_hash:
            it.settings_hash = settings_hash(self.preset_key, self.template(it), self.presets.get("gop_seconds", 2),
                                             self.filters.build(it.info, it.cls), self.auto_cfg)

    def _find_prediction(self, it: Item, mode: Optional[str] = None) -> Optional[Prediction]:
        """The latest prediction of this very file with the current settings and FFmpeg, or None."""
        self._identify(it)
        try:
            r = self.history.prediction(it.fingerprint, it.settings_hash, self.tools.ffmpeg_version, mode)
            rows = self.history.trials_of(r["id"]) if r else []
        except Exception as e:              # sqlite3.Error, a locked database ...: just search as usual
            self.rep.warning(f"{it.rel}: 读取预测记录失败，重新搜索：{e}")
            return None
        if not r:
            return None
        c = self.auto_cfg
        segs: Dict[str, quality.Segment] = {}
        trials = []
        for t in rows:
            results = []
            for g in t["segments"]:
                if g["kind"] == "校验点":
                    continue
                segs.setdefault(g["kind"], quality.Segment(
                    g["kind"], g["start_s"], it.info.duration if g["kind"] == "整片" else c["seg"]))
                worst = [(g["start_s"], g["vmaf_min"])] if g["vmaf_min"] is not None else []
                results.append(quality.SegResult(g["kind"], g["start_s"], g["vmaf_mean"], g["vmaf_low"], worst,
                                                 size=g["sample_bytes"] or 0))
            trials.append(quality.Trial(t["q"], t["vmaf_mean"], t["vmaf_low"], t["sample_bytes"] or 0,
                                        t["seconds"] or 0.0, results))
        if not segs:
            return None
        return Prediction(int(r["final_q"]), r["q_source"] == "auto", r["predict_mode"] == MODE_EXACT,
                          str(r["processed_at"] or "")[:16].replace("T", " "), r["limit_segment"] or "",
                          int(r["est_bytes"] or 0), list(segs.values()), trials)

    def _efficient(self, info: MediaInfo, bpp: Optional[float]) -> str:
        """Reason text when the source is already HEVC / AV1 at a low bits-per-pixel, else ""."""
        cfg = self.settings.get("skip_efficient", {})
        if self.efficient_mode != "copy" or bpp is None:
            return ""
        codec = (info.video.get("codec_name") or "").lower()
        limit = {"hevc": cfg.get("hevc_bpp", 0.05), "av1": cfg.get("av1_bpp", 0.04)}.get(codec)
        if limit is None or bpp >= float(limit):
            return ""
        return f"源已高效（{codec.upper()}，bpp {bpp:.3f} < {float(limit):g}）"

    def describe_q(self, it: Item) -> str:
        """Quality column of the preview: what this file will be encoded with."""
        c, w = self.auto_cfg, self.q_word
        if it.q_plan == "copy":
            return f"不重压，直接复制原片：{it.copy_reason}"
        if it.pred is not None:
            return f"{w} {it.pred.q}（使用预测结果，不再搜索）" + ("，整片校验" if c["full_check"] else "")
        if it.q_plan == "auto":
            first = f"，从 {quality.start_q(c['lo'], c['hi'], it.window)} 开始" if it.window else ""
            return f"自动（{w} {c['lo']}～{c['hi']}{first}）" + ("，整片校验" if c["full_check"] else "")
        extra = [f"保留 {':'.join(it.out_chroma)}"] if it.out_chroma != "420" else []
        if it.bonus:
            extra.append(f"{it.cls.chroma} {it.bonus:+d}")
        if it.q_plan == "manual":
            extra.append("手动")
        elif self.opt.quality_offset:
            extra.append(f"偏移 {self.opt.quality_offset:+d}")
        if it.q_plan == "short":
            extra.append("短于阈值，用预设")
        elif it.q_plan == "hdr":
            extra.append("HDR 跳过，用预设")
        if it.efficient:                                  # quick test: only a hint
            extra.append(f"{it.efficient}，正式运行会直接复制")
        return f"{w} {it.quality}" + (f"（{'，'.join(extra)}）" if extra else "")

    def _quality(self, cls: Classification, out_chroma: str) -> Tuple[int, int]:
        """The bonus makes up for the colour detail lost on the way to 4:2:0. A CQ given by hand is used as it is."""
        if self.manual_q is not None:
            return self.manual_q, 0
        bonus = self.preset.get("bonus_422", 0) if cls.chroma in ("422", "444") and out_chroma == "420" else 0
        return self.preset["quality"] + bonus + self.opt.quality_offset, bonus

    def _make_plan(self, in_dir: Path, out_dir: Path) -> Plan:
        opt, rep = self.opt, self.rep
        backend, self.preset_key = backends.select_backend(opt.mode, opt.codec, self.tools, self.presets, rep.warning)
        self.backend = backend
        self.preset = self.presets["presets"][self.preset_key]
        self._setup_quality(rep)

        files = scan(in_dir, out_dir)
        manifest = None if opt.predict_only else Manifest(out_dir, logs_dir(self.settings) / LISTS_DIR)
        if manifest is not None:
            manifest.frozen = bool(opt.test_seconds)
            if manifest.problem:
                rep.warning(manifest.problem)
            elif not manifest.known and not opt.test_seconds and self._has_videos(out_dir, in_dir, files):
                rep.warning("输出文件夹里已有视频，但没有找到压缩记录，可能会重复压缩（文件夹改过名或搬过家时会这样）")
        items: List[Item] = []
        for f in files:
            rel = str(f.relative_to(in_dir))
            try:
                st = f.stat()
            except OSError as e:
                items.append(Item(f, rel, None, result=FileResult(f, rel, status=ST_FAILED, notes=[str(e)])))
                continue
            it = Item(f, rel, st, prev=manifest.get(rel) if manifest is not None else None)
            if manifest is not None and not opt.test_seconds:
                done = manifest.is_done(rel, st.st_size, st.st_mtime_ns, out_dir, self.settings_key, opt.redo_changed)
                if done:
                    note = {DONE: "之前已完成", CHECK_FAILED: "之前成品检查失败，放的是原片；要重试就删掉它"
                            }.get(done.get("status"), "之前压完比原文件大，已丢弃")
                    it.result = FileResult(f, rel, output=out_dir / done.get("output", ""),
                                           out_name=Path(done.get("output", "")).name, in_size=st.st_size,
                                           status=ST_SKIPPED, notes=[note])
            items.append(it)

        todo = [it for it in items if it.result is None]
        for it in todo:
            if self.cancel.cancelled:
                raise Cancelled()
            try:
                it.info = probe_file(it.src, self.tools.ffprobe, self.et)
                it.cls = classify(it.info, self.settings, it.rel, opt.force_type)
                it.when = name_time(it.info, capture_time(it.info, it.cls.device_code, self.settings),
                                    [*reversed(Path(it.rel).parts[:-1]), in_dir.name])
                it.out_chroma = backends.used_chroma(opt.chroma, it.cls.chroma)
                it.quality, it.bonus = self._quality(it.cls, it.out_chroma)
                self._plan_quality(it)
                if it.odd and opt.test_seconds:
                    it.result = FileResult(it.src, it.rel, in_size=it.stat.st_size, status=ST_SKIPPED,
                                           notes=[f"{it.odd}，正式运行会直接复制原片"])
                elif manifest is not None and not self._ori(it):
                    why = "画面是正方形，不知道算横还是竖，先跳过"
                    it.result = FileResult(it.src, it.rel, in_size=it.stat.st_size, status=ST_SKIPPED, notes=[why])
                    rep.warning(f"{it.rel}：{why}（在 settings.local.json 的 naming.square 写 HOR 或 VRT 后再运行）")
            except Exception as e:              # ProbeError, OSError, odd data: only this file is left out
                it.result = FileResult(it.src, it.rel, in_size=it.stat.st_size, status=ST_FAILED,
                                       notes=[f"无法读取：{e}"])
                rep.error(f"{it.rel}: 无法读取（{e}）")
        for c in sorted({it.out_chroma for it in todo if it.result is None and it.q_plan != "copy"}):
            self._need_chroma(c)
        if manifest is not None:
            named = [it for it in todo if it.result is None]
            self._assign_names(named, manifest, out_dir)
            numbered = [it for it in named if it.when.numbered]
            if numbered:
                rep.warning(f"{len(numbered)} 个视频没有可用的拍摄时间，名字里用编号代替时间：" + "，".join(
                    f"{it.rel}（{it.when.source}）" for it in numbered[:3]) + (" 等" if len(numbered) > 3 else ""))
        return Plan(in_dir, out_dir, backend.label, self.preset_key, len(files), items, manifest)

    def _ori(self, it: Item) -> str:
        """HOR / VRT for the name; "" when nobody has said what a square is."""
        n = self.settings.get("naming", {})
        ori = orientation(it.info) or (n.get("square") if n.get("square") in ("HOR", "VRT") else "")
        return ori or ("" if "{ori}" in n.get("template", "") and it.info.display_size[0] else "HOR")

    def _test_name(self) -> "re.Pattern[str]":
        """Matches the names of quick tests."""
        a, _, b = self.settings.get("naming", {}).get("test_suffix", "_test{n}s").partition("{n}")
        return re.compile(rf"{re.escape(a)}\d+{re.escape(b)}(_\d+)?$", re.IGNORECASE)

    def _has_videos(self, out_dir: Path, in_dir: Path, files: List[Path]) -> bool:
        """Are there videos where the outputs of these files go? Those of quick tests do not count."""
        test = self._test_name()
        for folder in {out_dir / f.parent.relative_to(in_dir) for f in files}:
            if folder.is_dir() and any(p.suffix.lower() in VIDEO_EXTS and ".partial." not in p.name.lower()
                                       and not test.search(p.stem) for p in folder.iterdir()):
                return True
        return False

    def _run(self, in_dir: Path, out_dir: Path, plan: Optional[Plan]) -> BatchSummary:
        opt, rep = self.opt, self.rep
        rep.info(f"输入   : {in_dir}")
        rep.info(f"输出   : {out_dir}")
        rep.info(f"ffmpeg : {self.tools.ffmpeg} ({self.tools.ffmpeg_version})")
        if self.et.available:
            rep.info(f"exiftool: {self.tools.exiftool}")
        else:
            rep.warning("找不到 exiftool：跳过元数据补写和处理标签（tools/exiftool/exiftool.exe 或 PATH）。")

        if plan is None:
            plan = self._make_plan(in_dir, out_dir)
        else:
            for ev in plan.messages:          # shown in the preview; repeat them for the log file
                rep.emit(ev)
        manifest, items = plan.manifest, plan.items
        c = self.auto_cfg
        rep.info(f"编码   : {plan.backend_label} / {plan.preset_key}  "
                 + (f"自动寻找 {self.q_word}（每段 VMAF 平均 ≥ {c['target_mean']:g} 且第{c['pct']:g}百分位 ≥ "
                    f"{c['target_p5']:g}，{self.min_text()}，范围 {c['lo']}～{c['hi']}"
                    + ("，整片校验" if c["full_check"] else "") + "）" if self.auto_on
                    else f"手动指定 {self.q_word} {self.manual_q}" if self.manual_q is not None
                    else f"基准 {self.q_word} {self.preset['quality']}  质量偏移 {opt.quality_offset:+d}")
                 + ("  AQ 开" if self.aq_applied else "")
                 + (f"  测试模式：每个文件只压前 {opt.test_seconds} 秒" if opt.test_seconds else ""))
        if self.auto_on:
            rep.info(f"VMAF   : {quality.vmaf_mode(self.tools.ffmpeg)}")
        to_encode = plan.to_encode
        n_skip = len(plan.skipped)
        rep.info(f"视频   : 共 {plan.total} 个，本次要压 {len(to_encode)} 个，跳过 {n_skip} 个"
                 + (f"，无法读取 {len(plan.failed)} 个" if plan.failed else ""))
        rep.emit(BatchPlanned(plan.total, len(to_encode), n_skip))

        if opt.dry_run:
            for it in to_encode:
                rep.info(f"{it.rel}  ->  {it.out_rel}   [{it.cls.type}, {it.cls.device_code}, "
                         f"{'' if it.q_plan == 'copy' else self.enc_name + ' '}{self.describe_q(it)}, {it.when.source}: {it.when.iso()}]")
                for n in it.cls.notes:
                    rep.info(f"    {n}")
            return BatchSummary([], 0, out_dir)

        if not opt.test_seconds:
            for text in manifest.prepare():
                rep.warning(text)
            if manifest.migrated:
                rep.info(f"完成记录已移到 {manifest.path}，原来的文件备份在 {manifest.migrated}")
        cancelled = False
        for idx, it in enumerate(to_encode, 1):
            if self.cancel.cancelled:
                cancelled = True
                break
            try:
                it.result = self._encode_one(it, idx, len(to_encode), manifest)
            except KeyboardInterrupt:
                self.cancel.cancel()
                self._drop_partial(it)
                it.result = FileResult(it.src, it.rel, status=ST_CANCELLED, in_size=it.stat.st_size)
            except Exception as e:              # whatever goes wrong with one file, the others go on
                it.result = self._failed(it, idx, manifest, e)
            if it.result.status == ST_CANCELLED:
                cancelled = True
                rep.warning("已停止，未完成的文件已删除。")
                break
        if manifest.save_error:
            try:
                manifest.save()
            except OSError as e:
                rep.warning(f"完成记录没能写入 {manifest.path}，下次可能会重新压这些文件：{e}")
        if not opt.test_seconds:
            try:
                self._project_info(manifest, out_dir, to_encode)
            except Exception as e:              # the videos are finished: nothing here may spoil that
                rep.warning(f"没能写入 {project_info.NAME}（不影响视频）：{e}")
        results = [it.result for it in items if it.result is not None]
        summary = BatchSummary(results, 0, out_dir, history_csv=self.history.csv_path, cancelled=cancelled,
                               input_dir=in_dir, totals=manifest.totals(out_dir), test_mode=bool(opt.test_seconds))
        self._log_summary(summary)
        rep.emit(BatchFinished(summary))
        return summary

    def _project_info(self, manifest: Manifest, out_dir: Path, items: List[Item]):
        """Summaries for the _info.json of the project folders this run has put something into."""
        script = project_info.script_path(self.settings)
        done = [it for it in items if it.result is not None and it.result.status != ST_CANCELLED]
        if script is None or not done:
            return
        name, by_folder = project_info.NAME, {}
        touched = {project_info.project_of(out_dir, it.out_rel): it for it in done}
        if None in touched:
            folder = (out_dir / touched.pop(None).out_rel).parent
            self.rep.info(f"没写 {name}：{folder} 不是“日期_地点_事件”的文件夹")
        for e in manifest.entries.values() if touched else ():
            by_folder.setdefault(project_info.project_of(out_dir, e.get("output", "")), []).append(e)
        args = [str(a) for a in self.v_template]
        speed = next((f" {b}" for a, b in zip(args, args[1:]) if a == "-preset"), "")
        version = tagging.version()
        for folder in sorted(touched):
            data = project_info.summary(by_folder.get(folder, []), out_dir, version,
                                        backends._encoder_of(args) + speed)
            if not data:
                continue
            why = project_info.write(script, folder, data)
            if why:
                self.rep.warning(f"没能写入 {folder / name}（不影响视频）：{why}")
            else:
                self.rep.info(f"压缩汇总已写入 {folder / name}")

    def _drop_partial(self, it: Item):
        """Delete the half-written file, only if this run made it."""
        if self._partial is None:
            return
        try:
            self._partial.unlink()
        except OSError:                         # already gone
            pass
        self._partial = None

    def _claim(self, it: Item, out_path: Path) -> Path:
        """Create the .partial file for out_path. Fails when there is one already: writing into it would
        destroy somebody's file, or the original itself when it is a hard link to it."""
        tmp = out_path.with_name(out_path.stem + ".partial" + out_path.suffix)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if same_folder(out_path.parent, it.src.parent):
            raise RuntimeError(f"输出位置就是原片所在的文件夹，没有写入：{out_path.parent}")
        try:
            with open(tmp, "xb"):
                pass
        except FileExistsError:
            try:
                link = os.path.samefile(tmp, it.src)
            except OSError:
                link = False
            raise RuntimeError(f"已经有 {tmp.name}" + ("，它是原片的硬链接（写它就等于写原片）" if link else "")
                               + "，没有覆盖。请确认后移走或改名，再重新运行") from None
        self._partial = tmp
        return tmp

    def _publish(self, it: Item, tmp: Path, out_path: Path) -> Path:
        """Give a complete .partial file its final name; when a file has turned up there, the next free name."""
        final = out_path
        while True:
            try:
                _rename_new(tmp, final)
                break
            except FileExistsError:
                names = {p.stem.lower() for p in out_path.parent.iterdir()}
                final = out_path.with_name(dedupe(out_path.stem, names) + out_path.suffix)
        self._partial = None
        if final != out_path:
            self.rep.warning(f"  {out_path.name} 已经存在，没有覆盖，改名为 {final.name}")
            it.out_rel = (PurePosixPath(it.out_rel).parent / final.name).as_posix()
        self._set_times(it, final)
        self._own[final] = _identity(final)
        return final

    def _is_own(self, path: Path) -> bool:
        """Is this still the file this run put there?"""
        try:
            return self._own.get(path) == _identity(path)
        except OSError:
            return False

    # ------------------------------------------------------------------ the original
    def _open_source(self, it: Item) -> str:
        """Fingerprint of the original before the work starts. It must still be the file that was previewed."""
        st = it.src.stat()
        fp = fingerprint(it.src, st.st_size, st.st_mtime_ns)
        if fp is None:
            raise SourceProblem("无法读取原片")
        if (st.st_size, st.st_mtime_ns) != (it.stat.st_size, it.stat.st_mtime_ns) \
                or it.fingerprint not in (None, fp):
            raise SourceProblem("原片和读取信息时不一样了，可能还在复制；等它复制完再运行")
        it.fingerprint = fp
        return fp

    def _source_unchanged(self, it: Item):
        try:
            st = it.src.stat()
            same = fingerprint(it.src, st.st_size, st.st_mtime_ns) == it.fingerprint
        except OSError:
            same = False
        if not same:
            raise SourceProblem("原片在压缩期间变了或读不到了（前后指纹不一致），成品作废")

    def _check_source(self, it: Item) -> verify.Decoded:
        """Decode the original completely; SourceProblem when it is damaged."""
        audio = [s for s, _, _, action in self._audio_plan(it.info) if action in ("copy", "encode")]
        d, problems = verify.check_source(self.tools.ffmpeg, self.tools.ffprobe, it.info, audio, self.cancel)
        if problems:
            raise SourceProblem("原片损坏：" + "；".join(problems))
        self.rep.info(f"  原片检查：完整解码 {d.video.frames} 帧，没有错误（{d.seconds:.1f} 秒）")
        return d

    def _failed(self, it: Item, idx: int, manifest: Manifest, e: Exception) -> FileResult:
        """An error nothing else handled (output locked, disk full, damaged original ...): the file failed."""
        self._drop_partial(it)
        why = str(e) or type(e).__name__
        self.rep.error(f"  失败：{why}")
        res = FileResult(it.src, it.rel, output=self.out_dir / it.out_rel, out_name=Path(it.out_rel).name,
                         in_size=it.stat.st_size, status=ST_FAILED, notes=[f"失败：{why}"])
        if not self.opt.test_seconds:
            manifest.record(it.rel, it.stat.st_size, it.stat.st_mtime_ns, it.out_rel, FAILED, self.settings_key)
        if isinstance(e, SourceProblem):
            self._record(it, res, None, None)
        self.rep.emit(FileFinished(idx, res))
        return res

    def _exiftool_on(self, path: Path, write: Callable[[], Optional[str]]) -> Optional[str]:
        """Let ExifTool change a file of this run. Its temporary file, which it leaves behind when it is
        killed, is removed if this run made it."""
        left = path.with_name(path.name + "_exiftool_tmp")
        mine = not os.path.lexists(left)
        try:
            return write()
        finally:
            if mine and left.exists():
                try:
                    left.unlink()
                except OSError:
                    pass

    def _copy_tags(self, it: Item, tmp_path: Path, res: FileResult, q: int):
        """ExifTool: tags of the original and the processing tag into the .partial file. A failure is only a
        warning. A file that is not smaller than the original gets no processing tag."""
        meta_cfg = self.settings.get("metadata", {})
        it.tag = Tag()
        text = None
        smaller = lambda: tmp_path.stat().st_size < self._in_size(it)
        if self.opt.write_tag and smaller():
            it.tag.id = tagging.new_id()
            text = self._tag_text(it, q)
        if not (self.et.available and meta_cfg.get("exiftool_copy", True)):
            if text:
                it.tag.problem = "没写：需要 ExifTool"
            return
        e = self._exiftool_on(tmp_path, lambda: metadata.copy_tags(self.et, it.src, tmp_path,
                                                                   meta_cfg.get("map_to_xmp", True), text))
        if e:
            self.rep.warning(f"  ExifTool 补写元数据失败：{e}")
            res.notes.append(f"ExifTool 失败：{e}")
        it.tag.written = bool(text)
        if text and not smaller():               # the copied tags made it just as large as the original
            self._remove_tag(it, tmp_path)

    def _remove_tag(self, it: Item, path: Path):
        if not it.tag.written:
            return
        e = self._exiftool_on(path, lambda: metadata.remove_tag(self.et, path))
        if e:
            self.rep.warning(f"  没能去掉处理标签：{e}")
        it.tag = Tag()

    def _tag_text(self, it: Item, q: int) -> str:
        """What the finished file says about itself. Nothing about the user, the computer or the original's name."""
        args, c, cls = [str(a) for a in self.template(it)], self.auto_cfg, it.cls
        speed = next((args[i + 1] for i, a in enumerate(args[:-1]) if a == "-preset"), None)
        auto = it.q_plan == "auto"
        hit = {TOP: "upper", BOTTOM: "lower", None: "none"}[self.limit_hit(q)]
        return tagging.build(
            vidpack=tagging.version(), id=it.tag.id, date=tagging.today(), encoder=backends._encoder_of(args),
            preset=self.preset_key + (f"/{speed}" if speed else ""), chroma=it.out_chroma, type=cls.type,
            type_source="manual" if cls.manual else "auto",
            cq_mode=it.q_plan if it.q_plan in CQ_MODES else "preset",       # short videos and HDR are not searched
            cq_range=f"{c['lo']}-{c['hi']}" if auto else None, cq=q, limit=hit if auto else None,
            search=SEARCH_VERSION if auto else None)

    def _check_tag(self, it: Item, format_tags: Dict[str, str], res: FileResult):
        """Is the processing tag really there? If not, that is noted and the file stays as it is."""
        if not (it.tag.written and self.opt.verify):
            return
        found = tagging.read(format_tags)
        if not found:
            it.tag.problem = "没写好：成品里没有"
        elif tagging.parse(found).get("id") != it.tag.id:
            it.tag.problem = "没写好：记录编号对不上"
        if it.tag.problem:
            self.rep.info(f"  处理标签{it.tag.problem}（不影响视频，文件照常保留）")

    def _in_size(self, it: Item) -> int:
        """Size of the original; in a quick test of the same part of it, estimated."""
        n, d = self.opt.test_seconds, it.info.duration
        return int(it.stat.st_size * n / d) if n and d > n else it.stat.st_size

    def _set_times(self, it: Item, path: Path):
        try:
            metadata.set_file_times(path, it.stat)
        except OSError as e:
            self.rep.warning(f"  没能写入文件时间：{e}")

    # ------------------------------------------------------------------ names
    def _assign_names(self, items: List[Item], manifest: Manifest, out_dir: Path):
        naming = self.settings.get("naming", {})
        ext = "." + self.container
        test_suffix = naming.get("test_suffix", "_test{n}s").format(n=self.opt.test_seconds) \
            if self.opt.test_seconds else ""
        taken: Dict[str, Set[str]] = {}         # per folder: names in use, on the disk or in the record
        on_disk: Dict[str, Set[str]] = {}

        def taken_in(d: str) -> Set[str]:
            if d not in taken:
                s: Set[str] = set()
                for rel in manifest.reserved_outputs():
                    pd, _, name = rel.rpartition("/")
                    if pd == d.lower():         # reserved_outputs() is lower-case
                        s.add(Path(name).stem)
                folder = out_dir / d if d else out_dir
                on_disk[d] = {p.stem.lower() for p in folder.iterdir()} if folder.is_dir() else set()
                s |= on_disk[d]
                taken[d] = s
            return taken[d]

        def order(it: Item):
            """By capture time, then those without one by name (clip2 before clip10): the same in every run."""
            by_name = [int(x) if x.isdecimal() else x for x in re.split(r"(\d+)", it.rel.lower())]
            return it.when.numbered, datetime.min if it.when.numbered else it.when.local, by_name

        test = self._test_name()
        for it in sorted(items, key=order):
            d = Path(it.rel).parent.as_posix()
            d = "" if d == "." else d
            cmp = CMP if it.q_plan != "copy" or made_by_ffmpeg(it.info) else ""
            base = render_name(naming.get("template", "{date}_{time}_{src}_{type}"), it.when.local,
                               it.cls.device_code, it.cls.type, naming, "N001" if it.when.numbered else it.when.text,
                               self._ori(it), size_mark(it.info), cmp) + test_suffix
            names = taken_in(d)
            prev = it.prev.get("output", "") if it.prev else ""
            prev_stem = Path(prev).stem
            prev_dir = Path(prev).parent.as_posix() if prev else ""
            own = bool(it.prev) and it.prev.get("status") in (DONE, DISCARDED_LARGER)
            if prev and not self.opt.test_seconds and prev_dir in (d or ".",) \
                    and core(prev_stem) == core(base) \
                    and prev_stem.lower() not in on_disk[d] and (own or prev_stem.lower() not in names):
                # same source before, and its output is gone: use the name again
                stem = without_cmp(prev_stem) + (f"_{CMP}" if without_cmp(base) != base else "")
                names.discard(prev_stem.lower())
            else:
                # quick tests and complete runs do not take numbers from each other
                stem = dedupe(base, {n for n in names if bool(test.search(n)) == bool(test_suffix)})
            names.add(stem.lower())
            e = it.src.suffix.lower() if it.q_plan == "copy" else ext     # a copied original keeps its format
            it.out_rel = f"{d}/{stem}{e}" if d else f"{stem}{e}"

    # ------------------------------------------------------------------ one file
    def _encode_one(self, it: Item, idx: int, total: int, manifest: Manifest) -> FileResult:
        if it.q_plan == "copy":
            return self._copy_one(it, idx, total, manifest)
        opt, rep, info, cls = self.opt, self.rep, it.info, it.cls
        out_path = self.out_dir / it.out_rel
        tmp_path = self._claim(it, out_path)       # refuse now, not after a long search ...
        self._drop_partial(it)                     # ... but leave nothing behind while searching
        t_file = monotonic()
        res = FileResult(it.src, it.rel, output=out_path, out_name=out_path.name, device=cls.device_code,
                         hdr_type=cls.type, in_size=it.stat.st_size)
        res.notes += cls.notes

        # ---- video (the quality value may still change below: automatic search) ----
        q, bonus = it.quality, it.bonus
        gop = max(1, round(info.fps * self.presets.get("gop_seconds", 2)))
        res.encoder = it.encoder_label
        vf = self.filters.build(info, cls)
        color_args = self._color_args(info)

        # ---- audio: every track decided on its own ----
        a_cfg = self.presets.get("audio", {})
        a_maps, a_args, a_desc = [], [], []
        dropped, subs, lost = verify.stream_plan(info, self.settings.get("streams", {}).get("drop", []))
        for s, name, tag, action in self._audio_plan(info):
            if action == "bad":
                lost.append(f"音轨 #{s.get('index')}（{name or tag or '未知编码'}）")
                continue
            if action == "skip":
                msg = f"跳过音轨 #{s.get('index')}（{name or tag or '未知编码'}，FFmpeg 无法处理"
                msg += "，iPhone 空间音频）" if "apac" in (name, tag) else "）"
                rep.warning(f"{it.rel}: {msg}")
                res.notes.append(msg)
                continue
            k = len(a_maps)
            a_maps += ["-map", f"0:{s['index']}"]
            if action == "copy":
                a_args += [f"-c:a:{k}", "copy"]
                a_desc.append(f"{name} 直接复制")
            else:
                a_args += [f"-c:a:{k}", a_cfg.get("fallback_codec", "aac"),
                           f"-b:a:{k}", a_cfg.get("fallback_bitrate", "320k")]
                a_desc.append(f"{name}→{a_cfg.get('fallback_codec', 'aac').upper()} {a_cfg.get('fallback_bitrate')}")
        n_audio = len(a_maps) // 2
        for k, s in enumerate(subs):               # the other tracks that MP4 can hold
            a_maps += ["-map", f"0:{s['index']}"]
            a_args += [f"-c:s:{k}", "copy" if s.get("codec_name") == "mov_text" else "mov_text"]
        gyro = verify.gyro_track(info)
        if gyro and opt.gopro_data:
            a_maps += ["-map", f"0:{gyro['index']}"]
            a_args += ["-c:d", "copy"]

        v = info.video
        desc = (f"{v.get('codec_name')} {v.get('width')}x{v.get('height')} {info.pix_fmt} {info.fps:.2f}fps "
                f"{cls.type}（{cls.device_name or cls.device_code}，{it.when.source} {it.when.iso()}）"
                f" → {res.encoder}，音频 {', '.join(a_desc) or '无'}")
        rep.emit(FileStarted(idx, total, it.src, out_path, desc))
        if it.efficient:
            rep.info(f"  {it.efficient}：正式运行会直接复制原片，快速测试照常压缩")
        for n in cls.notes:
            rep.info(f"  {n}")
        changes = []
        dropped = [d for d in dropped if d != verify.COVER_LABEL]     # known only when the output is there
        if dropped:
            changes.append(f"按清单丢弃：{'、'.join(dropped)}")
        if info.bit_depth > verify.OUTPUT_BITS:
            changes.append(f"位深 {info.bit_depth}-bit → {verify.OUTPUT_BITS}-bit")
        chroma = ":".join(it.out_chroma)
        if cls.chroma in ("422", "444") and cls.chroma != it.out_chroma:
            changes.append(f"色度 {':'.join(cls.chroma)} → {chroma}")
        for n in changes:
            rep.info(f"  {n}")
        res.notes += changes
        self._open_source(it)
        if not opt.test_seconds:
            it.decoded = self._check_source(it)
        if lost:
            why = f"放不进成品、也不在丢弃清单里（settings.json 的 streams.drop）：{'、'.join(lost)}"
            if not opt.test_seconds:
                return self._check_failed(it, idx, manifest, res, [why], None, None, None)
            rep.warning(f"  {why}；正式运行会判失败")
            res.notes.append(f"{why}；正式运行会判失败")
        if opt.chroma != it.out_chroma:
            rep.info(f"  选了 {':'.join(opt.chroma)}，但原片是 {':'.join(cls.chroma)}，按 {chroma} 压")
        elif it.out_chroma != "420":
            rep.info(f"  输出 {chroma} 10-bit，不用 4:2:2 加成")
        if cls.chroma in ("422", "444") and it.out_chroma == "420":
            why = {"auto": "（自动寻找时不用 4:2:2 加成）", "manual": "（手动指定时不用 4:2:2 加成）"}
            rep.info(f"  {cls.chroma} 素材 → 4:2:0 10-bit" + why.get(it.q_plan, f"，质量加成 {bonus:+d}"))
        if info.is_vfr:
            rep.info("  可变帧率：保留原始时间戳")

        search, reuse = None, None
        check: Dict[str, Any] = {}             # auto CQ extras for the record: segments, eye check, full check
        if it.pred is not None:
            p = it.pred
            q, bonus = p.q, 0
            check.update(segments=p.segments, gop=gop, color_args=color_args, search_trials=p.trials, limit=p.limit)
            res.q_note = "使用预测结果"
            how = f"{p.made_at} 的{MODE_EXACT if p.exact else MODE_DEFAULT}预测"
            rep.info(f"  → 使用预测结果 {self.q_word} {q}（{how}，文件、设置、FFmpeg 都没变），跳过搜索")
            res.notes.append(f"使用预测结果（{how}）")
            if not p.reached:
                rep.warning(f"  预测时范围内没有每段都达标的 {self.q_word}，用的是范围下限")
                res.notes.append("预测时未达标，用范围下限")
        elif it.q_plan == "auto":
            try:
                search, segs, secs, reuse = self._search_q(it, gop, color_args, keep_whole=not vf)
                check.update(segments=segs, search_seconds=secs, gop=gop, color_args=color_args,
                             search_trials=search.trials)
                q, bonus = search.q, 0
                bt = search.best_trial
                c = self.auto_cfg
                limit = self._limit_text(search)
                check["limit"] = limit
                if search.reached:
                    res.q_note = f"自动，试 {len(search.trials)} 次"
                    rep.info(f"  → 采用 {self.q_word} {q}（每段都达标的最大值"
                             + ("" if search.exact else f"；次数用完，{q + 1} 没有试")
                             + f"，试编码 {len(search.trials)} 次，"
                             f"{_fmt_time(secs)}）；{limit}")
                else:
                    res.q_note = "未达标，用范围下限"
                    msg = (f"未达标：范围内没有每段都达标的 {self.q_word}，用 {self.q_word} {q}；试过最好的一档 "
                           f"VMAF {bt.mean:.2f} / 第{c['pct']:g}百分位 {bt.low:.2f}；{limit}")
                    rep.warning("  " + msg)
                    res.notes.append(msg)
                worst = bt.worst(3) if bt else []
                check["worst"] = worst
                if worst and worst[0][1] < c["eye_below"]:
                    check["eye"] = (f"样片最低帧 {worst[0][1]:.2f}（{_fmt_mmss_ms(worst[0][0])}）"
                                    f"低于 {c['eye_below']:g}")
            except (RuntimeError, OSError, ValueError) as e:
                search = None
                res.q_note = "自动寻找失败，用预设"
                rep.warning(f"  自动寻找 CQ 失败，改用预设 {self.q_word} {q}：{e}")
                res.notes.append(f"自动寻找失败：{e}")
        else:
            res.q_note = {"short": "预设，短于阈值", "hdr": "预设，HDR 跳过", "manual": "手动"}.get(it.q_plan, "预设")
            if bonus:
                res.q_note += f"，{cls.chroma} 加成 {bonus:+d}"
            if opt.quality_offset and it.q_plan != "manual":
                res.q_note += f"，偏移 {opt.quality_offset:+d}"
        if it.q_plan == "hdr":
            res.notes.append("HDR 跳过自动寻找")
        if reuse is not None:
            res.q_note += "，用整片试编码"
            rep.info(f"  整片样片就是最终画面：直接用 {self.q_word} {q} 的试编码，不再重压，只加上音频和元数据")
        if check.get("eye"):
            rep.warning(f"  需肉眼检查：{check['eye']}（只是提示，不影响选择）")
            res.notes.append(f"需肉眼检查：{check['eye']}")
        res.quality = q
        res.encoder = self._label(q)

        def make_cmd(qq: int, reuse_: Optional[Path]) -> List[str]:
            """The whole encode command at quality qq (also used for a step-down re-encode)."""
            v_args = [str(a).format(q=qq, gop=gop) for a in self.template(it)]
            cmd = [self.tools.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats",
                   "-progress", "pipe:1", "-y"]
            if reuse_ is not None:
                # the chosen whole-file trial already is the video: copy it, take audio and metadata from the source
                # (the trial has no audio and starts at 0: put back the delay of video that starts after the audio)
                delay = ["-itsoffset", f"{info.video_delay:.6f}"] if info.video_delay > 0 else []
                cmd += [*delay, "-i", str(reuse_), "-noautorotate", "-i", str(it.src), "-map", "0:v:0"]
                cmd += [m.replace("0:", "1:", 1) if m.startswith("0:") else m for m in a_maps]
                cmd += ["-c:v", "copy"] + a_args + ["-map_metadata", "1"]
            else:
                cmd += ["-noautorotate", "-i", str(it.src)]
                if opt.test_seconds:
                    cmd += ["-t", str(opt.test_seconds)]
                cmd += ["-map", f"0:{v['index']}"] + a_maps
                if vf:
                    cmd += ["-vf", vf]
                cmd += v_args + color_args + a_args + ["-fps_mode", "passthrough", "-map_metadata", "0"]
            for k in tagging.KEYS:                         # an original made by vidpack: its tag is not about this file
                if k in info.format_tags:
                    cmd += ["-metadata", f"{k}="]
            cmd += ["-movflags", "+faststart" + ("+use_metadata_tags" if self._ffmpeg_keys() else ""),
                    "-f", CONTAINER_FORMAT[self.container], str(tmp_path)]
            return cmd

        cmd = make_cmd(q, reuse)

        expect = min(opt.test_seconds, info.duration) if opt.test_seconds and info.duration else info.duration
        t0 = monotonic()
        self._claim(it, out_path)
        ok, err, cancelled = False, "", False
        try:
            code, err = self._run_ffmpeg(cmd, expect, idx)
            cancelled = self.cancel.cancelled
            ok = code == 0 and tmp_path.exists() and not cancelled
        except KeyboardInterrupt:
            cancelled = True
            self.cancel.cancel()
        finally:
            if not ok:
                self._drop_partial(it)         # never leave a half-written file behind
            if reuse is not None:
                shutil.rmtree(reuse.parent, ignore_errors=True)
        if cancelled:
            res.status = ST_CANCELLED
            return res
        if not ok:
            res.status = ST_FAILED
            res.seconds = monotonic() - t0
            last = err.strip().splitlines()[-1] if err.strip() else f"exit code {code}"
            res.notes.append(f"ffmpeg 失败：{last}")
            rep.error(f"  失败：{last}")
            if not opt.test_seconds:
                manifest.record(it.rel, it.stat.st_size, it.stat.st_mtime_ns, it.out_rel, FAILED, self.settings_key)
            self._record(it, res, search, check)
            rep.emit(FileFinished(idx, res))
            return res

        # ---- metadata (on the .partial file, so a final name always means a complete file) ----
        self._copy_tags(it, tmp_path, res, q)
        res.seconds = monotonic() - t0

        # ---- only a file that passes gets its final name ----
        problems = self._verify(it, tmp_path, expect, res, n_audio, len(subs))
        if problems:
            return self._check_failed(it, idx, manifest, res, problems, tmp_path, search, check)
        self._source_unchanged(it)
        out_path = self._publish(it, tmp_path, out_path)
        res.output, res.out_name = out_path, out_path.name

        # ---- picture quality: the file is complete from here on, stopping keeps it ----
        try:
            if search is not None or it.pred is not None:
                new_q = self._full_check(it, out_path, res, check)
                if new_q is not None:
                    out_path = self._reencode(it, idx, q, new_q, make_cmd(new_q, None), out_path, expect,
                                              res, check, n_audio, len(subs))
                self._eye_shots(it, out_path, check)
                hit = self.limit_hit(res.quality)
                if hit:
                    res.q_note += f"，撞{hit}"
                    rep.info(f"  撞{hit}：{self.q_word} {res.quality} 是自动搜索范围 {self.auto_cfg['lo']}～"
                             f"{self.auto_cfg['hi']} 的{hit}，最合适的值可能在范围外")
            elif it.q_plan == "manual" and opt.measure_vmaf:
                self._measure_only(it, out_path, check)
        except KeyboardInterrupt:
            self.cancel.cancel()
            self._drop_partial(it)
            rep.info("  已停止：跳过剩下的检查（这个文件已经压完，保留）")
        except Exception as e:                  # a failed check does not make the finished file a failure
            self._drop_partial(it)
            rep.warning(f"  检查没有做完，文件已保留：{e}")
            res.notes.append(f"检查没有做完：{e}")

        out_size = out_path.stat().st_size
        in_size = self._in_size(it)
        res.in_size, res.out_size = in_size, out_size
        seg = "，同一片段估算" if opt.test_seconds else ""
        took = _fmt_time(monotonic() - t_file)
        if check.get("search_seconds"):
            took += f"（寻找 {_fmt_time(check['search_seconds'])}，压制 {_fmt_time(res.seconds)}）"
        rep.success(f"  完成，用时 {took}：{_fmt_mb(in_size)} → {_fmt_mb(out_size)}"
                    f"（{out_size / in_size:.0%}{seg}）")

        status = DONE
        if out_size >= in_size:
            res.status = ST_LARGER
            if opt.test_seconds:
                hint = {"copy": "正式运行会改为复制原片", "discard": "正式运行会丢弃这个输出",
                        "keep": "正式运行会保留并警告"}[self.larger]
                res.notes.append(f"输出不比原文件小，{hint}")
                rep.warning(f"  输出不比原文件小，{hint}。")
            elif self.larger == "discard":
                self._remove_own(out_path)
                res.notes.append("比原文件大，已丢弃")
                rep.warning("  输出不比原文件小，已删除，下次不会再压它。")
                status = DISCARDED_LARGER
            elif self.larger == "copy":
                enc_size = out_size
                new_rel = self._copy_rel(it).as_posix()
                new_path = self.out_dir / new_rel
                try:
                    self._remove_own(out_path)
                    new_path = self._copy_source(it, new_path)
                except (OSError, RuntimeError) as e:
                    self._drop_partial(it)
                    res.status = ST_FAILED
                    res.notes.append(f"压完更大，复制原片失败：{e}")
                    rep.error(f"  压完更大，复制原片失败：{e}")
                    manifest.record(it.rel, it.stat.st_size, it.stat.st_mtime_ns, it.out_rel, FAILED,
                                    self.settings_key)
                    self._record(it, res, search, check)
                    rep.emit(FileFinished(idx, res))
                    return res
                it.out_rel, out_path = (PurePosixPath(new_rel).parent / new_path.name).as_posix(), new_path
                res.output, res.out_name = new_path, new_path.name
                out_size = res.out_size = new_path.stat().st_size
                res.encoder, res.q_note = "直接复制", f"压完更大（{_fmt_mb(enc_size)}），已复制原片"
                res.notes.append(f"压完 {_fmt_mb(enc_size)} 不比原文件小，已改为复制原片")
                rep.warning(f"  压完 {_fmt_mb(enc_size)} 不比原文件小，已改为复制原片：{new_path.name}")
            else:
                res.notes.append("输出不比原文件小，保留原文件可能更好")
                rep.warning("  输出不比原文件小，保留原文件可能更好。")
        if gyro and res.encoder != "直接复制" and status == DONE:
            if it.gyro_kept:
                res.notes.append(verify.GYRO_KEPT)
                rep.info(f"  {verify.GYRO_KEPT}")
            else:
                why = "GoPro 数据轨（gpmd）保留失败" if opt.gopro_data else "按选项没有保留 GoPro 数据轨（gpmd）"
                res.notes.append(f"{why}：{verify.GYRO_GONE}")
                rep.warning(f"  {res.notes[-1]}")
        if not opt.test_seconds:
            more = {"encoder": res.encoder, "type": cls.type, "in_size": in_size,
                    "out_size": out_size if status == DONE else 0}
            if status == DONE and res.encoder != "直接复制":
                more["q"] = res.quality
                if check.get("full") and not check.get("steps_applied"):    # else measured before the last encode
                    more["vmaf"] = round(check["full"]["mean"], 1)
                if check.get("eye"):
                    more["eye"] = True
            manifest.record(it.rel, it.stat.st_size, it.stat.st_mtime_ns, it.out_rel, status, self.settings_key, more)
        self._record(it, res, search, check)
        rep.emit(FileFinished(idx, res))
        return res

    def _remove_own(self, path: Path):
        if not self._is_own(path):
            raise RuntimeError(f"{path.name} 已经不是刚才压出来的文件，没有删除")
        path.unlink()

    def _copy_rel(self, it: Item) -> PurePosixPath:
        """Where the original goes when it takes the place of its encode: it was not compressed, so no CMP."""
        rel = PurePosixPath(it.out_rel)
        stem = rel.stem if made_by_ffmpeg(it.info) else without_cmp(rel.stem)
        return rel.with_name(stem + it.src.suffix.lower())

    def _copy_source(self, it: Item, out_path: Path) -> Path:
        """Copy the original unchanged to out_path (through a .partial name), keeping its file times.
        Returns where it is: another name when out_path is taken by now."""
        tmp_path = self._claim(it, out_path)
        shutil.copyfile(it.src, tmp_path)
        if not verify.same_bytes(it.src, tmp_path, self.cancel):
            self._source_unchanged(it)
            raise OSError("复制出来的文件和原片不一样")
        self._source_unchanged(it)
        return self._publish(it, tmp_path, out_path)

    def _keep_failed(self, it: Item, bad: Path):
        """Move an output that failed its check to logs/failed/, the latest one of each original only."""
        self._remove_tag(it, bad)
        key = hashlib.sha1(str(it.src).lower().encode("utf-8", "replace")).hexdigest()[:8]
        folder = logs_dir(self.settings) / FAILED_DIR
        dst = folder / f"{Path(it.out_rel).stem}_{key}{bad.suffix}"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            for old in folder.glob(f"*_{key}.*"):
                old.unlink()
            shutil.move(str(bad), str(dst))
            self._partial = None
            self.rep.info(f"  没通过检查的成品移到 {dst}（{_fmt_mb(dst.stat().st_size)}）")
        except OSError as e:
            self._drop_partial(it)
            self.rep.warning(f"  没通过检查的成品移不到 {folder}，已删除：{e}")

    def _failed_space(self) -> Tuple[int, int]:
        """(files, bytes) in logs/failed/."""
        try:
            sizes = [p.stat().st_size for p in (logs_dir(self.settings) / FAILED_DIR).iterdir() if p.is_file()]
        except OSError:
            sizes = []
        return len(sizes), sum(sizes)

    def _check_failed(self, it: Item, idx: int, manifest: Manifest, res: FileResult, problems: List[str],
                      bad: Optional[Path], search, check: Optional[Dict[str, Any]]) -> FileResult:
        """The output is not acceptable: the original is copied instead (or nothing, with larger = discard)."""
        rep, why = self.rep, "；".join(problems)
        res.status = ST_CHECK
        res.notes.append(f"{ST_CHECK}：{why}")
        rep.error(f"  {ST_CHECK}：{why}")
        if bad is not None:
            self._keep_failed(it, bad)
        status = FAILED                             # tried again next time
        res.output, res.out_name = None, ""
        if self.larger == "discard":
            res.notes.append("没有输出")
        else:
            rel = self._copy_rel(it)
            try:
                path = self._copy_source(it, self.out_dir / rel)
                it.out_rel = (rel.parent / path.name).as_posix()
                res.output, res.out_name, res.out_size = path, path.name, path.stat().st_size
                res.encoder, res.q_note, res.quality = "直接复制", f"{ST_CHECK}，已复制原片", None
                res.notes.append("已复制原片")
                rep.warning(f"  已改为复制原片：{path.name}")
                status = CHECK_FAILED
            except (OSError, RuntimeError) as e:
                self._drop_partial(it)
                res.notes.append(f"复制原片也失败：{e}")
                rep.error(f"  复制原片也失败，没有输出：{e}")
        manifest.record(it.rel, it.stat.st_size, it.stat.st_mtime_ns, it.out_rel, status, self.settings_key,
                        {"reason": why})
        self._record(it, res, search, check)
        rep.emit(FileFinished(idx, res))
        return res

    def _copy_one(self, it: Item, idx: int, total: int, manifest: Manifest) -> FileResult:
        """Source already efficient, or its size cannot be encoded: copy it unchanged."""
        rep = self.rep
        q_note = "宽高是奇数，未重压" if it.odd else "源已高效，未重压"
        out_path = self.out_dir / it.out_rel
        res = FileResult(it.src, it.rel, output=out_path, out_name=out_path.name, device=it.cls.device_code,
                         hdr_type=it.cls.type, in_size=it.stat.st_size, encoder="直接复制",
                         q_note=q_note)
        rep.emit(FileStarted(idx, total, it.src, out_path, f"{it.copy_reason} → 直接复制原片，不重压"))
        if it.cls.manual_note:
            rep.info(f"  {it.cls.manual_note}")
            res.notes.append(it.cls.manual_note)
        self._open_source(it)
        it.decoded = self._check_source(it)
        t0 = monotonic()
        try:
            out_path = self._copy_source(it, out_path)
            res.output, res.out_name = out_path, out_path.name
        except OSError as e:
            self._drop_partial(it)
            res.status = ST_FAILED
            res.notes.append(f"复制失败：{e}")
            rep.error(f"  复制失败：{e}")
            manifest.record(it.rel, it.stat.st_size, it.stat.st_mtime_ns, it.out_rel, FAILED, self.settings_key)
            self._record(it, res, None, None)
            rep.emit(FileFinished(idx, res))
            return res
        res.seconds = monotonic() - t0
        res.out_size = out_path.stat().st_size
        res.notes.append(it.odd + "，直接复制原片" if it.odd else q_note)
        rep.success(f"  已复制，用时 {_fmt_time(res.seconds)}：{_fmt_mb(res.out_size)}（原片，未重压）")
        manifest.record(it.rel, it.stat.st_size, it.stat.st_mtime_ns, it.out_rel, DONE, self.settings_key,
                        {"encoder": "copy", "type": it.cls.type, "in_size": it.stat.st_size,
                         "out_size": res.out_size})
        self._record(it, res, None, None)
        rep.emit(FileFinished(idx, res))
        return res

    def _audio_plan(self, info: MediaInfo) -> List[Tuple[Dict[str, Any], str, str, str]]:
        """Every audio track: (stream, codec name, codec tag, skip | bad | copy | encode).
        skip = listed in settings.json audio.skip_codecs; bad = FFmpeg does not know the codec."""
        copy_codecs = set(self.presets.get("audio", {}).get("copy_codecs", []))
        skip = {c.lower() for c in self.settings.get("audio", {}).get("skip_codecs", [])}
        out = []
        for s in info.audio:
            name = (s.get("codec_name") or "").lower()
            tag = (s.get("codec_tag_string") or "").lower()
            action = ("skip" if name in skip or tag in skip else "bad" if name in ("", "none", "unknown")
                      else "copy" if name in copy_codecs else "encode")
            out.append((s, name, tag, action))
        return out

    # ------------------------------------------------------------------ automatic CQ
    @staticmethod
    def _color_args(info: MediaInfo) -> List[str]:
        args: List[str] = []
        if info.video.get("color_range") in ("pc", "tv"):
            args += ["-color_range", info.video["color_range"]]
        for key, flag in (("color_primaries", "-color_primaries"), ("color_transfer", "-color_trc"),
                          ("color_space", "-colorspace")):
            if info.color(key):
                args += [flag, info.color(key)]
        return args

    def _search_q(self, it: Item, gop: int, color_args: List[str], keep_whole: bool = True):
        """Encode the sample segments at trial quality values and measure each with VMAF (few trials,
        see quality.bisect_search). Returns (SearchResult, the segments, seconds it took, reuse):
        when the only segment is the whole video (and keep_whole), reuse is the chosen trial encode,
        which then becomes the output video as it is; the caller removes its folder."""
        c, info, rep = self.auto_cfg, it.info, self.rep
        t_start = monotonic()
        win, vidx = c["seg"], info.video["index"]
        windows = quality.complexity_windows(self.tools.ffprobe, it.src, vidx, info.duration, win, cancel=self.cancel)
        looks = {}
        if not quality.whole_only(info.duration, win):
            looks = quality.look_per_second(self.tools.ffmpeg, it.src, vidx, cancel=self.cancel)
        segs = quality.plan_segments(windows, looks, info.duration, win)
        fps = info.fps or 30.0
        if len(segs) == 1:
            where = f"视频太短，切不出 5 段不重叠的样片：用整片（{info.duration:.1f} 秒）"
        else:
            where = "5 段样片 " + "、".join(f"{g.kind} {_fmt_mmss(g.start)}" for g in segs) + f"，各 {win:g} 秒"
        first = f"（{it.window_note}）" if it.window else ""
        rep.info(f"  自动寻找 {self.q_word}：{where}；范围 {c['lo']}～{c['hi']}{first}；"
                 f"每段都要 VMAF 平均 ≥ {c['target_mean']:g} 且第{c['pct']:g}百分位 ≥ {c['target_p5']:g}")

        whole = keep_whole and len(segs) == 1 and segs[0].kind == "整片"
        keep_dir = Path(tempfile.mkdtemp(prefix="vidpack_whole_")) if whole else None
        with tempfile.TemporaryDirectory(prefix="vidpack_cq_") as work:
            def measure(q: int) -> quality.Trial:
                t = self._trial(it, segs, q, gop, color_args, Path(work), keep_dir)
                ok = t.passes(c["target_mean"], c["target_p5"])
                rep.info(f"    试 {self.q_word} {q}：{'达标' if ok else '未达标'}（{t.seconds:.0f} 秒）  "
                         + "  ".join(f"{x.kind} {x.mean:.2f}/{x.low:.2f}" for x in t.segments)
                         + "".join(f"；{self._spot_text(x)}" for x in t.segments if x.spots))
                return t

            try:
                result = quality.bisect_search(measure, c["lo"], c["hi"], c["target_mean"], c["target_p5"],
                                               window=it.window)
            except BaseException:
                if keep_dir is not None:
                    shutil.rmtree(keep_dir, ignore_errors=True)
                raise
        reuse = None
        if keep_dir is not None:
            for f in keep_dir.iterdir():
                if f.name != f"q{result.q}.mp4":
                    f.unlink()
            reuse = keep_dir / f"q{result.q}.mp4"
            if not reuse.exists():
                shutil.rmtree(keep_dir, ignore_errors=True)
                reuse = None
        return result, segs, monotonic() - t_start, reuse

    def _trial(self, it: Item, segs: List[quality.Segment], q: int, gop: int, color_args: List[str], work: Path,
               keep_dir: Optional[Path] = None, known: Optional[Dict[str, quality.SegResult]] = None) -> quality.Trial:
        """Encode each segment at q exactly like the real encode and measure it with VMAF.
        known: results already measured at this q (by kind), reused instead of encoding again.
        A 校验点 segment, and a whole video used as the sample, also get their low-frame spots
        (whole-file check rule)."""
        c, fps, vidx = self.auto_cfg, it.info.fps or 30.0, it.info.video["index"]
        t0, frames, size, results = monotonic(), [], 0, []
        v_args = [str(a).format(q=q, gop=gop) for a in self.template(it)]
        for i, g in enumerate(segs):
            if self.cancel.cancelled:
                raise Cancelled()
            if known and g.kind in known:
                results.append(known[g.kind])
                continue
            seg = work / f"q{q}_{i}_{g.kind}.mp4"
            cut = [] if g.kind == "整片" else ["-ss", f"{g.start:.3f}", "-t", f"{g.length:g}"]
            cmd = [self.tools.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                   "-noautorotate", *cut, "-i", str(it.src), "-map", f"0:{vidx}", *v_args, *color_args,
                   "-an", "-sn", "-dn", "-fps_mode", "passthrough", "-f", "mp4", str(seg)]
            r = run_tool(cmd, cancel=self.cancel)
            if r.returncode != 0 or not seg.exists():
                raise RuntimeError("试编码失败：" + (quality.first_error(r.stderr) or f"exit {r.returncode}"))
            seg_bytes = seg.stat().st_size
            size += seg_bytes
            vm = quality.vmaf(self.tools.ffmpeg, seg, it.src, work, ref_args=cut, model=c["model"],
                              scale_height=c["scale"], tag=f"q{q}_{i}", cancel=self.cancel)
            if keep_dir is not None:
                seg.replace(keep_dir / f"q{q}.mp4")
            else:
                seg.unlink()
            if not vm.frames:
                raise RuntimeError(f"VMAF 没有算出任何帧（{g.kind}）")
            sr = quality.SegResult(g.kind, g.start, vm.mean, vm.low(c["pct"]),
                                   [(g.start + n / fps, v) for n, v in vm.worst(3)], size=seg_bytes)
            if g.kind == "校验点" or (g.kind == "整片" and c["full_check"]):
                sr.spots = quality.low_frame_spots(vm.frames, fps, c["low_vmaf"], c["low_share"], c["low_window"],
                                                   offset=g.start)
            results.append(sr)
            frames += vm.frames
        pool = [x for x in results]
        vr_mean = sum(x.mean for x in pool) / len(pool) if pool else 0.0
        vr_low = min((x.low for x in pool), default=0.0)
        if frames and not known:
            vr = quality.VmafResult(frames)
            vr_mean, vr_low = vr.mean, vr.low(c["pct"])
        return quality.Trial(q, vr_mean, vr_low, size, monotonic() - t0, results)

    def _spot_text(self, g: quality.SegResult) -> str:
        """The worst second of a segment, e.g. "0:03.2 起 1 秒内低于 87 的帧占 40%"."""
        s = max(g.spots, key=lambda x: x.share)
        return f"{_fmt_mmss_ms(s.peak)} 起 {self.auto_cfg['low_window']:g} 秒内低于 {self.auto_cfg['low_vmaf']:g} 的帧占 {s.share:.0%}"

    def _limit_text(self, search) -> str:
        """Which segment kept the CQ from going higher, e.g. "卡住的：CQ 31 最暗 第5百分位 89.20"."""
        c, w = self.auto_cfg, self.q_word
        g = search.limit
        if g is None:
            return f"已到范围上限 {w} {c['hi']}" if search.q == c["hi"] else f"试编码次数用完，{w} {search.q} 以上没有试"
        lack_mean, lack_low = g.mean - c["target_mean"], g.low - c["target_p5"]
        if g.spots and min(lack_mean, lack_low) >= 0:
            what = self._spot_text(g)
        else:
            what = f"第{c['pct']:g}百分位 {g.low:.2f}" if lack_low <= lack_mean else f"平均 {g.mean:.2f}"
        return f"卡住的：{w} {search.limit_q} {g.kind} {what}"

    def full_check_applies(self, it: Item, check: Dict[str, Any]) -> bool:
        c = self.auto_cfg
        segs = check.get("segments") or []
        return (bool(c["full_check"]) and it.info.duration >= c["full_min"]
                and not (len(segs) == 1 and segs[0].kind == "整片"))

    def _measure_only(self, it: Item, out_path: Path, check: Dict[str, Any]):
        """CQ by hand, with the measurement asked for: note the VMAF of the finished file, change nothing."""
        if it.cls.hdr:
            self.rep.info("  HDR 不测 VMAF")
            return
        self._whole_vmaf(it, out_path, check, "测 VMAF")

    def _whole_vmaf(self, it: Item, out_path: Path, check: Dict[str, Any], what: str) -> Optional[Dict[str, Any]]:
        """VMAF of every frame of the finished file, also kept in check["full"]. None: stopped or failed."""
        c, rep, fps = self.auto_cfg, self.rep, it.info.fps or 30.0
        t0 = monotonic()
        cut = ["-t", str(self.opt.test_seconds)] if self.opt.test_seconds else []
        try:
            with tempfile.TemporaryDirectory(prefix="vidpack_full_") as work:
                vm = quality.vmaf(self.tools.ffmpeg, out_path, it.src, Path(work), ref_args=cut, model=c["model"],
                                  scale_height=c["scale"], tag="full", cancel=self.cancel)
            if not vm.frames:
                raise RuntimeError("VMAF 没有算出任何帧")
        except Cancelled:
            rep.info(f"  已停止：跳过{what}（这个文件已经压完，保留）")
            return None
        except (RuntimeError, OSError, ValueError) as e:
            rep.warning(f"  {what}失败：{e}")
            return None
        spots = quality.low_frame_spots(vm.frames, fps, c["low_vmaf"], c["low_share"], c["low_window"])
        full = dict(mean=vm.mean, low=vm.low(c["pct"]), frames=len(vm.frames),
                    worst=[(n / fps, v) for n, v in vm.worst(3)], seconds=monotonic() - t0, spots=spots)
        check["full"] = full
        rep.info(f"  {what}（逐帧，{full['frames']} 帧，{_fmt_time(full['seconds'])}）："
                 f"VMAF 平均 {full['mean']:.2f} / 第{c['pct']:g}百分位 {full['low']:.2f}；最低 "
                 + "、".join(f"{v:.2f}（{_fmt_mmss_ms(t)}）" for t, v in full["worst"]))
        return full

    def _full_check(self, it: Item, out_path: Path, res: FileResult, check: Dict[str, Any]) -> Optional[int]:
        """Whole-file VMAF of the finished file (every frame). When a 1-second window has too many low
        frames, its worst stretch becomes a 6th sample segment and the q steps down (see
        quality.step_down) until all 6 segments pass and the 6th has no such window.
        Returns the q to encode again with, or None (keep the file)."""
        c, rep, w = self.auto_cfg, self.rep, self.q_word
        if not self.full_check_applies(it, check):
            if c["full_check"]:
                why = "用整片当样片，寻找时已经按同样的规则逐帧检查过" if len(check.get("segments") or []) == 1 \
                    else f"短于 {c['full_min']:g} 秒"
                rep.info(f"  整片校验：跳过（{why}）")
            return None
        full = self._whole_vmaf(it, out_path, check, "整片校验")
        if full is None:
            return None
        spots = full["spots"]
        rule = f"1 秒内低于 {c['low_vmaf']:g} 的帧占 ≥ {c['low_share']:.0%}"
        if not spots:
            rep.info(f"  没有{rule}的地方，保留 {w} {res.quality}")
            if full["worst"] and full["worst"][0][1] < c["eye_below"]:
                msg = f"整片最低帧 {full['worst'][0][1]:.2f}（{_fmt_mmss_ms(full['worst'][0][0])}）低于 {c['eye_below']:g}"
                check["eye"] = (check["eye"] + "；" + msg) if check.get("eye") else msg
                rep.warning(f"  需肉眼检查：{msg}（只是提示）")
                res.notes.append(f"需肉眼检查：{msg}")
            return None

        spot = max(spots, key=lambda g: g.share)
        trigger = (f"{_fmt_mmss_ms(spot.start)}～{_fmt_mmss_ms(spot.end)}，最多的 1 秒（{_fmt_mmss_ms(spot.peak)} 起）"
                   f"低分帧 {spot.low_frames}/{spot.frames}（{spot.share:.0%}）")
        check["trigger"] = trigger
        check["q_before"] = res.quality
        rep.warning(f"  整片校验发现{rule}：{trigger}" + (f"，另有 {len(spots) - 1} 处" if len(spots) > 1 else ""))
        sixth = quality.Segment("校验点", quality.spot_segment(spot, it.info.duration, c["low_window"], c["seg"]),
                                c["seg"])
        segs = list(check["segments"]) + [sixth]
        by_q = {t.q: t for t in (check.get("search_trials") or [])}
        q0 = res.quality
        try:
            with tempfile.TemporaryDirectory(prefix="vidpack_down_") as work:
                def measure(q: int) -> quality.Trial:
                    known = {x.kind: x for x in by_q[q].segments} if q in by_q else None
                    t = self._trial(it, segs, q, check["gop"], check["color_args"], Path(work), known=known)
                    six = t.segments[-1]
                    good = ok(t)
                    rep.info(f"    降档试 {w} {q}：{'通过' if good else '未通过'}（{t.seconds:.0f} 秒）  "
                             + "  ".join(f"{x.kind} {x.mean:.2f}/{x.low:.2f}" for x in t.segments)
                             + (f"；校验点仍有低分帧 {six.spots[0].share:.0%}" if six.spots else "；校验点无低分帧密集处"))
                    return t

                def ok(t: quality.Trial) -> bool:
                    return t.passes(c["target_mean"], c["target_p5"])

                rep.info(f"  第 6 段样片：校验点 {_fmt_mmss_ms(sixth.start)} 起 {sixth.length:g} 秒"
                         f"（只看平均 ≥ {c['target_mean']:g} 和 1 秒低分帧占比，不看第{c['pct']:g}百分位）；"
                         f"从 {w} {q0 - 1} 往下逐档试，最多降 {c['max_down']} 档")
                down = quality.step_down(measure, ok, q0, c["lo"], c["max_down"])
        except Cancelled:
            rep.info(f"  已停止：不降档，保留 {w} {q0} 的文件")
            return None
        except (RuntimeError, OSError, ValueError) as e:
            rep.warning(f"  降档试编码失败，保留 {w} {q0}：{e}")
            return None
        check["down_trials"] = down.trials
        check["steps"] = down.steps
        check["segments"] = segs
        if not down.passed:
            msg = (f"整片校验：{trigger}；降到 {w} {down.q}（{down.steps} 档）仍不达标" if down.steps
                   else f"整片校验：{trigger}；已在范围下限 {w} {q0}，不能再降")
            check["eye"] = (check["eye"] + "；" + msg) if check.get("eye") else msg
            check["eye_times"] = [spot.peak + c["low_window"] / 2]
            rep.warning(f"  需肉眼检查：{msg}")
            res.notes.append(f"需肉眼检查：{msg}")
        if down.steps == 0:
            return None
        rep.info(f"  → 降到 {w} {down.q}（降 {down.steps} 档）"
                 + ("" if self.opt.predict_only else "，完整重压一次，之后不再校验"))
        return down.q

    def _reencode(self, it: Item, idx: int, q0: int, q: int, cmd: List[str], out_path: Path,
                  expect: float, res: FileResult, check: Dict[str, Any], n_audio: int, n_subs: int) -> Path:
        """Encode the whole file again at q; replace the first output only when this one passes its check.
        Returns the file that counts now."""
        rep, w = self.rep, self.q_word
        t0 = monotonic()
        first_tag = it.tag

        def keep(why: str) -> Path:
            it.tag = first_tag
            self._drop_partial(it)
            msg = f"{why}，保留 {w} {q0} 的文件"
            rep.warning(f"  {msg}")
            res.notes.append(msg)
            check["steps_applied"] = 0
            return out_path

        try:
            tmp_path = self._claim(it, out_path)
        except (OSError, RuntimeError) as e:
            return keep(f"不能降档重压（{e}）")
        ok = False
        try:
            code, err = self._run_ffmpeg(cmd, expect, idx)
            ok = code == 0 and tmp_path.exists() and not self.cancel.cancelled
        except KeyboardInterrupt:
            self.cancel.cancel()
            err = ""
        if not ok:
            return keep("降档重压" + ("已停止" if self.cancel.cancelled else
                                  "失败：" + ((err or "").strip().splitlines()[-1:] or ["?"])[0]))
        self._copy_tags(it, tmp_path, res, q)
        problems = self._verify(it, tmp_path, expect, res, n_audio, n_subs)
        if problems:
            self._keep_failed(it, tmp_path)
            return keep(f"降档重压的成品没通过检查（{'；'.join(problems)}）")
        try:
            self._source_unchanged(it)
            if self._is_own(out_path):              # the only file ever replaced: the first output of this run
                os.replace(tmp_path, out_path)
                self._partial = None
                self._set_times(it, out_path)
                self._own[out_path] = _identity(out_path)
            else:
                out_path = self._publish(it, tmp_path, out_path)
                res.output, res.out_name = out_path, out_path.name
        except (OSError, RuntimeError) as e:        # the first output is open in a player ...
            return keep(f"降档重压后无法替换文件（{e}）")
        res.seconds += monotonic() - t0
        res.quality, res.encoder = q, self._label(q)
        res.q_note += f"，整片校验降 {q0 - q} 档（{q0}→{q}）"
        check["steps_applied"] = q0 - q
        rep.info(f"  降档重压完成（{_fmt_time(monotonic() - t0)}）：{w} {q0} → {q}")
        return out_path

    def _eye_shots(self, it: Item, out_path: Path, check: Dict[str, Any]):
        """Comparison screenshots of the spots that need a look, into logs/compare/<output name>/."""
        if not check.get("eye"):
            return
        rep = self.rep
        times = check.get("eye_times") or \
            [t for t, _ in (check.get("full") or {}).get("worst") or check.get("worst") or []]
        folder = logs_dir(self.settings) / "compare" / out_path.stem
        try:
            shots = compare.shots(self.tools.ffmpeg, it.src, out_path, times, folder, cancel=self.cancel)
        except Cancelled:
            rep.info("  已停止：跳过对比截图")
            return
        except OSError as e:
            rep.warning(f"  对比截图失败：{e}")
            return
        check["shots"] = folder
        rep.info(f"  对比截图 → {folder}：" + "；".join(x.describe() for x in shots))

    # ------------------------------------------------------------------ history
    def _record(self, it: Item, res: FileResult, search, check: Optional[Dict[str, Any]],
                extra: Optional[Dict[str, Any]] = None):
        """Write one history record. extra: column values that replace the ones worked out here."""
        info, cls, c, opt = it.info, it.cls, self.auto_cfg, self.opt
        self._identify(it)
        tagged = it.tag.id and res.output is not None and res.encoder != "直接复制"      # not for copies of the original
        if tagged and it.tag.written and it.tag.problem:       # without ExifTool the start of the log says it once
            res.notes.append(f"处理标签{it.tag.problem}")
        v = info.video
        w, h = int(v.get("width") or 0), int(v.get("height") or 0)
        if it.q_plan == "auto":
            src = "auto" if search and search.reached else "auto_not_reached" if search else "auto_failed"
            if search is None and it.pred is not None:
                src = "predicted" if it.pred.reached else "predicted_not_reached"
        else:
            src = it.q_plan
        bt = search.best_trial if search else None
        ck = check or {}
        full = ck.get("full")
        gpu, driver = gpu_info()
        rec = dict(
            source=it.rel, output=res.out_name, camera=cls.device_name or cls.device_code, iso=it.iso,
            iso_band=iso_band(it.iso), width=w, height=h, res_class=res_class(w, h), fps=round(info.fps, 3),
            duration_s=round(info.duration, 3), hdr_type=cls.type, type_source="手动" if cls.manual else "自动",
            auto_type=cls.auto_type, src_codec=v.get("codec_name"),
            bit_depth=cls.bit_depth, chroma=cls.chroma, out_chroma=None if it.q_plan == "copy" else it.out_chroma, src_kbps=info.bit_rate // 1000 if info.bit_rate else None,
            src_bytes=it.stat.st_size, src_bpp=round(it.bpp, 4) if it.bpp is not None else None,
            encoder="copy" if it.q_plan == "copy" else backends._encoder_of(self.v_template), preset=self.preset_key,
            base_q=self.preset["quality"], offset=0 if it.q_plan == "manual" else opt.quality_offset, final_q=res.quality, q_source=src,
            aq=int(self.aq_applied), auto_cq=int(self.auto_on),
            target_mean=c["target_mean"] if self.auto_on else None,
            target_p5=c["target_p5"] if self.auto_on else None,
            best_trial_mean=round(bt.mean, 3) if bt else None, best_trial_low=round(bt.low, 3) if bt else None,
            out_bytes=res.out_size or None, ratio=res.ratio, seconds=round(res.seconds, 1) if res.seconds else None,
            search_seconds=round(ck["search_seconds"], 1) if ck.get("search_seconds") else None,
            segments="、".join(f"{g.kind}@{_fmt_mmss(g.start)}" for g in ck.get("segments") or []) or None,
            limit_segment=ck.get("limit"), worst_frames=_worst_text(ck.get("worst")),
            needs_eye_check=ck.get("eye"),
            full_mean=round(full["mean"], 3) if full else None, full_p5=round(full["low"], 3) if full else None,
            full_worst=_worst_text(full.get("worst")) if full else None,
            full_seconds=round(full["seconds"], 1) if full else None,
            check_q_before=ck.get("q_before"), check_trigger=ck.get("trigger"),
            check_steps=ck.get("steps_applied", ck.get("steps")) if ck.get("trigger") else None,
            status=res.status, test_seconds=opt.test_seconds or 0, notes="；".join(res.notes),
            vidpack_version=__version__, ffmpeg_version=self.tools.ffmpeg_version, gpu=gpu, driver=driver,
            class_key=it.class_key, fingerprint=it.fingerprint,
            settings_hash=it.settings_hash if self.auto_on else None)
        searched = it.q_plan == "auto" and (search is not None or it.pred is not None)
        rec.update(cq_mode=opt.cq_mode, manual_cq=self.manual_q, auto_lo=c["lo"] if self.auto_on else None,
                   auto_hi=c["hi"] if self.auto_on else None, search_version=SEARCH_VERSION if self.auto_on else None,
                   limit_hit=self.limit_hit(res.quality) if searched else None)
        if tagged:
            rec.update(record_id=it.tag.id, tag=it.tag.problem or "已写入")
        rec.update(extra or {})
        trials = [dict(q=t.q, vmaf_mean=round(t.mean, 3), vmaf_low=round(t.low, 3), sample_bytes=t.size,
                       seconds=round(t.seconds, 1),
                       passed=t.passes(c["target_mean"], c["target_p5"]),
                       segments=[dict(kind=g.kind, start=round(g.start, 3), vmaf_mean=round(g.mean, 3),
                                      vmaf_low=round(g.low, 3),
                                      vmaf_min=round(g.worst[0][1], 3) if g.worst else None,
                                      sample_bytes=g.size or None)
                                 for g in t.segments])
                  for t in (search.trials if search else []) + list(ck.get("down_trials") or [])]
        try:
            self.history.add(rec, trials)
        except Exception as e:              # sqlite3.Error, a CSV opened in Excel (locked) ...
            self.rep.warning(f"  记录写入 logs/ 失败（CSV 是否正在用 Excel 打开？）：{e}")

    def _ffmpeg_keys(self) -> bool:
        """Should FFmpeg write QuickTime keys (use_metadata_tags)?

        auto: only when ExifTool will not run. If both write keys, the file ends up with two
        Keys boxes (FFmpeg's in moov/udta/meta, ExifTool's in moov/meta) and readers such as
        ffprobe pair keys with the wrong values. ExifTool copies every com.apple.quicktime.*
        key into the standard Apple location instead.
        """
        meta = self.settings.get("metadata", {})
        mode = meta.get("ffmpeg_metadata_tags", "auto")
        if isinstance(mode, bool):
            return mode
        return not (self.et.available and meta.get("exiftool_copy", True))

    def _run_ffmpeg(self, cmd: List[str], expect: float, idx: int):
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        self._proc = proc
        err_lines: List[str] = []
        reader = threading.Thread(target=lambda: err_lines.extend(proc.stderr), daemon=True)
        reader.start()   # drain stderr so the pipe never fills up
        speed, fps = "", 0.0
        try:
            for line in proc.stdout:
                if self.cancel.cancelled:
                    proc.kill()
                    break
                key, _, val = line.strip().partition("=")
                if key == "speed":
                    speed = val
                elif key == "fps":
                    fps = to_float(val)
                elif key == "out_time_us" and val.isdigit() and expect > 0:
                    done = int(val) / 1e6
                    frac = min(1.0, done / expect)
                    eta = None
                    sx = to_float(speed.rstrip("x"))
                    if sx > 0:
                        eta = (expect - done) / sx
                    self.rep.emit(FileProgress(idx, frac, speed, fps, eta))
            proc.wait()
        except BaseException:                   # Ctrl+C, or a listener that failed: never leave FFmpeg running
            proc.kill()
            proc.wait()
            raise
        finally:
            self._proc = None
        reader.join(timeout=5)
        proc.stdout.close()
        if not reader.is_alive():
            proc.stderr.close()
        return proc.returncode, "".join(err_lines)

    # ------------------------------------------------------------------ checks
    def _check_gyro(self, it: Item, out: MediaInfo):
        """Is the GoPro data track in the finished file? Its loss is a warning, not a failure (a quick test holds
        only a part of it)."""
        if verify.gyro_track(it.info) and self.opt.gopro_data:
            it.gyro_kept = verify.gyro_track(out) is not None if self.opt.test_seconds else \
                verify.same_gyro(self.tools.ffmpeg, it.info, out)

    def _verify(self, it: Item, out_path: Path, expect: float, res: FileResult, n_audio: int,
                n_subs: int) -> List[str]:
        """Compare a finished file with its original (see vidpack/verify.py). Returns what makes it unacceptable;
        in a quick test, or with the check turned off, that is only a warning. Metadata is always only a warning."""
        rep, info = self.rep, it.info

        def warn(msg: str):
            rep.warning("  " + msg)
            res.notes.append(msg)

        strict = self.opt.verify and not self.opt.test_seconds
        try:
            out_info = probe_file(out_path, self.tools.ffprobe)
        except (ProbeError, OSError, RuntimeError) as e:
            if strict:
                return [f"成品读不出来：{e}"]
            warn(f"输出无法读取，没有检查：{e}")
            return []
        self._check_gyro(it, out_info)
        if verify.has_cover(info):
            note = "封面图保留（ExifTool 当作标签复制）" if verify.has_cover(out_info) \
                else f"按清单丢弃：{verify.COVER_LABEL}"
            if note not in res.notes:               # a step-down checks a second time
                rep.info(f"  {note}")
                res.notes.append(note)
        audio = [s for s, _, _, action in self._audio_plan(info) if action in ("copy", "encode")]
        problems = verify.header_problems(info, out_info, audio, n_subs, it.out_chroma)
        secs = 0.0
        if strict:
            secs, more = verify.check_output(self.tools.ffmpeg, info, it.decoded, out_info, self.cancel)
            problems += more
            if problems:
                return problems
            rep.info(f"  成品检查：通过（完整解码和对比 {secs:.1f} 秒）")
        else:
            if expect > 0 and abs(out_info.duration - expect) > 1.5:
                problems.append(f"时长 {out_info.duration:.1f}s，应为 {expect:.1f}s，请检查")
            for p in problems:
                warn(p)

        if info.mastering or info.content_light:
            rep.info("  HDR10 元数据已保留")
        if info.dovi:
            if out_info.dovi:
                rep.info("  杜比视界配置已保留")
            else:
                warn(f"杜比视界层已丢失，按 {it.cls.base} 保留")

        self._check_tag(it, out_info.format_tags, res)

        # key metadata: capture time, GPS, make, model
        out_tags = self.et.read(out_path) if self.et.available else {}
        problems = metadata.compare(metadata.key_meta(info.exif, info.format_tags),
                                    metadata.key_meta(out_tags, out_info.format_tags))
        for p in problems:
            warn(f"元数据：{p}")
        return []

    # ------------------------------------------------------------------ summary
    def _log_summary(self, s: BatchSummary):
        rep = self.rep
        ok = [r for r in s.results if r.status in (ST_OK, ST_LARGER) and r.out_size]
        tin, tout = sum(r.in_size for r in ok), sum(r.out_size for r in ok)
        rep.info("")
        rep.info("=" * 46)
        rep.info(f"汇总：成功 {s.count(ST_OK)}，比原文件大 {s.count(ST_LARGER)}，跳过 {s.count(ST_SKIPPED)}，"
                 f"失败 {s.count(ST_FAILED)}，{ST_CHECK} {s.count(ST_CHECK)}" + ("（已中途停止）" if s.cancelled else ""))
        if tin:
            est = "（测试模式，按同一片段估算）" if s.test_mode else ""
            rep.info(f"本次：{_fmt_gb(tin)} → {_fmt_gb(tout)}，节省 {_fmt_gb(tin - tout)}（{1 - tout / tin:.0%}）{est}")
        else:
            rep.info("本次没有新压缩的文件。")
        n, ain, aout = s.totals
        if n and not s.test_mode:
            rep.info(f"累计：output 里已完成 {n} 个，{_fmt_gb(ain)} → {_fmt_gb(aout)}，"
                     f"共节省 {_fmt_gb(ain - aout)}（{1 - aout / ain:.0%}）")
        done = [r for r in s.results if r.status in (ST_OK, ST_LARGER) and r.q_note]
        if done:
            rep.info("各文件实际质量：")
            w = max(len(r.out_name) for r in done)
            for r in done:
                q = f"{self.q_word} {r.quality}（{r.q_note}）" if r.quality is not None else r.q_note
                rep.info(f"  {r.out_name.ljust(w)}  {q}  {_fmt_mb(r.in_size)} → {_fmt_mb(r.out_size)}")
        failed = [r.rel_source for r in s.results if r.status == ST_FAILED]
        if failed:
            rep.error("失败：" + "，".join(failed))
        gyro = [r.rel_source for r in s.results if any(verify.GYRO_GONE in n for n in r.notes)]
        if gyro:
            rep.warning(f"陀螺仪和 GPS 数据没有保留到成品里（只在原片里有）：{'，'.join(gyro)}")
        for r in s.results:
            if r.status == ST_CHECK:
                rep.error(f"！！{r.rel_source}：" + "；".join(r.notes))
        n, size = self._failed_space()
        if n:
            rep.info(f"没通过检查的成品：{logs_dir(self.settings) / FAILED_DIR} 里 {n} 个，占用 {_fmt_gb(size)}，不需要就可以删掉")
        rep.info(f"输出：{s.output_dir}")
        rep.info(f"记录：{s.history_csv}")
        rep.info("原文件没有被修改。删除任何东西之前请先检查结果。")
