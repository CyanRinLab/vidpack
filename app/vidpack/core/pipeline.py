"""Batch pipeline: scan -> probe -> classify -> name -> encode -> metadata -> verify -> report."""
from __future__ import annotations

import os
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Dict, List, Optional, Set, Tuple

from . import backends, metadata
from .classify import Classification, classify
from .config import default_paths, load_presets, load_settings
from .events import (ERROR, WARNING, ST_CANCELLED, ST_FAILED, ST_LARGER, ST_OK, ST_SKIPPED, BatchFinished, BatchPlanned,
                     BatchSummary, CancelToken, Event, FileFinished, FileProgress, FileResult, FileStarted,
                     LogEvent, Reporter)
from .exiftool import ExifTool
from .filters import FilterChain
from .manifest import DISCARDED_LARGER, DONE, FAILED, Manifest, write_report
from .naming import CaptureTime, capture_time, dedupe, render_name
from .probe import MediaInfo, ProbeError, ffprobe_json, first_video_stream, probe_file, to_float
from .tools import NO_WINDOW, Tools, find_tools

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".m4v", ".avi", ".mts", ".m2ts", ".mxf", ".wmv", ".webm", ".3gp"}
CONTAINER_FORMAT = {"mp4": "mp4", "mov": "mov"}


@dataclass
class JobOptions:
    input_dir: Optional[Path] = None      # None = settings paths.default_input (input/)
    output_dir: Optional[Path] = None     # None = input/ -> output/, a given folder -> <name>_vidpack beside it
    mode: str = "gpu"                    # gpu | cpu
    codec: str = "hevc"                  # hevc | av1
    quality_offset: int = 0
    test_seconds: int = 0
    discard_larger: Optional[bool] = None   # None = settings.json
    redo_changed: bool = False
    force_type: Optional[str] = None
    dry_run: bool = False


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
    quality: int = 0                     # final quality value (preset + 4:2:2 bonus + offset)
    bonus: int = 0
    encoder_label: str = ""              # e.g. "NVENC HEVC CQ 29"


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
    manifest: Manifest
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
    exclude_res = exclude.resolve() if exclude else None
    for root, dirs, files in os.walk(input_dir):
        rp = Path(root)
        dirs[:] = sorted(d for d in dirs
                         if not d.startswith(".") and (exclude_res is None or (rp / d).resolve() != exclude_res))
        for f in files:
            p = rp / f
            if p.suffix.lower() in VIDEO_EXTS and ".partial." not in f.lower() and not f.startswith("._"):
                out.append(p)
    return sorted(out, key=lambda p: str(p.relative_to(input_dir)).lower())


def _fmt_mb(n: int) -> str:
    return f"{n / 2**20:,.1f} MB"


def _fmt_gb(n: int) -> str:
    return f"{n / 2**30:.2f} GB" if abs(n) >= 2**30 else f"{n / 2**20:,.1f} MB"


def _fmt_time(sec: float) -> str:
    s = int(sec)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


class LogFileSink:
    """Writes log lines and per-file results to a UTF-8 text file."""

    def __init__(self, path: Path):
        self.path = path
        self.fh = open(path, "a", encoding="utf-8")

    def __call__(self, ev: Event):
        line = None
        if isinstance(ev, LogEvent):
            prefix = {"warning": "[警告] ", "error": "[错误] "}.get(ev.level, "")
            line = prefix + ev.message
        elif isinstance(ev, FileStarted):
            line = f"\n[{ev.index}/{ev.total}] {ev.source}\n  -> {ev.output}\n  {ev.description}"
        if line is not None:
            self.fh.write(f"{datetime.now():%H:%M:%S} {line}\n")
            self.fh.flush()

    def close(self):
        self.fh.close()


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
        out_cfg = self.settings.get("output", {})
        self.container = out_cfg.get("container", "mp4").lower()
        if self.container not in CONTAINER_FORMAT:
            raise ValueError(f"settings.json output.container 只能是 mp4 或 mov，现在是 {self.container}")
        self.discard_larger = out_cfg.get("discard_larger", False) if options.discard_larger is None \
            else options.discard_larger
        self._proc: Optional[subprocess.Popen] = None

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
        if out_dir == in_dir:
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
        stamp = f"{datetime.now():%Y%m%d_%H%M%S}"

        sink = None
        if not opt.dry_run:
            out_dir.mkdir(parents=True, exist_ok=True)
            sink = LogFileSink(out_dir / f"vidpack_log_{stamp}.txt")
            self.rep.subscribe(sink)
        try:
            summary = self._run(in_dir, out_dir, stamp, plan)
        finally:
            if sink:
                self.rep.unsubscribe(sink)
                sink.close()
        summary.seconds = monotonic() - start
        summary.log_file = sink.path if sink else None
        return summary

    def _quality(self, cls: Classification) -> Tuple[int, int]:
        bonus = self.preset.get("bonus_422", 0) if cls.chroma in ("422", "444") else 0
        return self.preset["quality"] + bonus + self.opt.quality_offset, bonus

    def _make_plan(self, in_dir: Path, out_dir: Path) -> Plan:
        opt, rep = self.opt, self.rep
        backend, self.preset_key = backends.select_backend(opt.mode, opt.codec, self.tools, self.presets, rep.warning)
        self.backend = backend
        self.preset = self.presets["presets"][self.preset_key]
        self.settings_key = f"{self.preset_key} q{self.preset['quality']}{opt.quality_offset:+d}"

        files = scan(in_dir, out_dir)
        manifest = Manifest(out_dir)
        items: List[Item] = []
        for f in files:
            rel = str(f.relative_to(in_dir))
            try:
                st = f.stat()
            except OSError as e:
                items.append(Item(f, rel, None, result=FileResult(f, rel, status=ST_FAILED, notes=[str(e)])))
                continue
            it = Item(f, rel, st, prev=manifest.get(rel))
            if not opt.test_seconds:
                done = manifest.is_done(rel, st.st_size, st.st_mtime_ns, out_dir, self.settings_key, opt.redo_changed)
                if done:
                    note = "之前已完成" if done.get("status") == DONE else "之前压完比原文件大，已丢弃"
                    it.result = FileResult(f, rel, output=out_dir / done.get("output", ""),
                                           out_name=Path(done.get("output", "")).name, in_size=st.st_size,
                                           status=ST_SKIPPED, notes=[note])
            items.append(it)

        todo = [it for it in items if it.result is None]
        for it in todo:
            if self.cancel.cancelled:
                break
            try:
                it.info = probe_file(it.src, self.tools.ffprobe, self.et)
                it.cls = classify(it.info, self.settings, it.rel, opt.force_type)
                it.when = capture_time(it.info, it.cls.device_code, self.settings)
                it.quality, it.bonus = self._quality(it.cls)
                it.encoder_label = self.preset["label"].format(q=it.quality)
            except (ProbeError, OSError, ValueError) as e:
                it.result = FileResult(it.src, it.rel, in_size=it.stat.st_size, status=ST_FAILED,
                                       notes=[f"无法读取：{e}"])
                rep.error(f"{it.rel}: 无法读取（{e}）")
        self._assign_names([it for it in todo if it.result is None], manifest, out_dir)
        return Plan(in_dir, out_dir, backend.label, self.preset_key, len(files), items, manifest)

    def _run(self, in_dir: Path, out_dir: Path, stamp: str, plan: Optional[Plan]) -> BatchSummary:
        opt, rep = self.opt, self.rep
        rep.info(f"输入   : {in_dir}")
        rep.info(f"输出   : {out_dir}")
        rep.info(f"ffmpeg : {self.tools.ffmpeg} ({self.tools.ffmpeg_version})")
        if self.et.available:
            rep.info(f"exiftool: {self.tools.exiftool}")
        else:
            rep.warning("找不到 exiftool：跳过元数据补写（tools/exiftool/exiftool.exe 或 PATH）。")

        if plan is None:
            plan = self._make_plan(in_dir, out_dir)
        else:
            for ev in plan.messages:          # shown in the preview; repeat them for the log file
                rep.emit(ev)
        manifest, items = plan.manifest, plan.items
        rep.info(f"编码   : {plan.backend_label} / {plan.preset_key}  质量偏移 {opt.quality_offset:+d}"
                 + (f"  测试模式：每个文件只压前 {opt.test_seconds} 秒" if opt.test_seconds else ""))
        to_encode = plan.to_encode
        n_skip = len(plan.skipped)
        rep.info(f"视频   : 共 {plan.total} 个，本次要压 {len(to_encode)} 个，已完成跳过 {n_skip} 个"
                 + (f"，无法读取 {len(plan.failed)} 个" if plan.failed else ""))
        rep.emit(BatchPlanned(plan.total, len(to_encode), n_skip))

        if opt.dry_run:
            for it in to_encode:
                rep.info(f"{it.rel}  ->  {it.out_rel}   [{it.cls.type}, {it.cls.device_code}, "
                         f"{it.encoder_label}, {it.when.source}: {it.when.iso()}]")
                for n in it.cls.notes:
                    rep.info(f"    {n}")
            return BatchSummary([], 0, out_dir)

        cancelled = False
        for idx, it in enumerate(to_encode, 1):
            if self.cancel.cancelled:
                cancelled = True
                break
            try:
                it.result = self._encode_one(it, idx, len(to_encode), manifest)
            except KeyboardInterrupt:
                self.cancel.cancel()
                out = self.out_dir / it.out_rel
                tmp = out.with_name(out.stem + ".partial" + out.suffix)
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
                it.result = FileResult(it.src, it.rel, status=ST_CANCELLED, in_size=it.stat.st_size)
            if it.result.status == ST_CANCELLED:
                cancelled = True
                rep.warning("已停止，未完成的文件已删除。")
                break
        results = [it.result for it in items if it.result is not None]
        report = out_dir / f"vidpack_report_{stamp}.csv"
        write_report(report, results)
        summary = BatchSummary(results, 0, out_dir, report_csv=report, cancelled=cancelled,
                               input_dir=in_dir, totals=manifest.totals(out_dir), test_mode=bool(opt.test_seconds))
        self._log_summary(summary)
        rep.emit(BatchFinished(summary))
        return summary

    # ------------------------------------------------------------------ names
    def _assign_names(self, items: List[Item], manifest: Manifest, out_dir: Path):
        naming = self.settings.get("naming", {})
        ext = "." + self.container
        test_suffix = naming.get("test_suffix", "_test{n}s").format(n=self.opt.test_seconds) \
            if self.opt.test_seconds else ""
        taken: Dict[str, Set[str]] = {}

        def taken_in(d: str) -> Set[str]:
            if d not in taken:
                s: Set[str] = set()
                for rel in manifest.reserved_outputs():
                    pd, _, name = rel.rpartition("/")
                    if pd == d:
                        s.add(Path(name).stem)
                if not self.opt.test_seconds:   # test outputs may overwrite earlier test outputs
                    folder = out_dir / d if d else out_dir
                    if folder.is_dir():
                        s.update(p.stem.lower() for p in folder.iterdir() if p.is_file())
                taken[d] = s
            return taken[d]

        # capture-time order makes _2, _3 stable from run to run
        for it in sorted(items, key=lambda i: (i.when.local, i.rel.lower())):
            d = Path(it.rel).parent.as_posix()
            d = "" if d == "." else d
            base = render_name(naming.get("template", "{date}_{time}_{src}_{type}"), it.when.local,
                               it.cls.device_code, it.cls.type, naming) + test_suffix
            names = taken_in(d)
            prev = it.prev.get("output", "") if it.prev else ""
            prev_stem = Path(prev).stem
            prev_dir = Path(prev).parent.as_posix() if prev else ""
            own = bool(it.prev) and it.prev.get("status") in (DONE, DISCARDED_LARGER)
            if prev and not self.opt.test_seconds and prev_dir in (d or ".",) \
                    and (prev_stem == base or prev_stem.startswith(base + "_")) \
                    and (own or prev_stem.lower() not in names):
                stem = prev_stem          # same source encoded before: keep its name
                names.discard(stem.lower())
            else:
                stem = dedupe(base, names)
            names.add(stem.lower())
            it.out_rel = f"{d}/{stem}{ext}" if d else f"{stem}{ext}"

    # ------------------------------------------------------------------ one file
    def _encode_one(self, it: Item, idx: int, total: int, manifest: Manifest) -> FileResult:
        opt, rep, info, cls = self.opt, self.rep, it.info, it.cls
        out_path = self.out_dir / it.out_rel
        tmp_path = out_path.with_name(out_path.stem + ".partial" + out_path.suffix)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        res = FileResult(it.src, it.rel, output=out_path, out_name=out_path.name, device=cls.device_code,
                         hdr_type=cls.type, in_size=it.stat.st_size)
        res.notes += cls.notes

        # ---- video ----
        q, bonus = it.quality, it.bonus
        gop = max(1, round(info.fps * self.presets.get("gop_seconds", 2)))
        v_args = [str(a).format(q=q, gop=gop) for a in self.preset["args"]]
        res.encoder = self.preset["label"].format(q=q)
        vf = self.filters.build(info, cls)

        color_args: List[str] = []
        if info.video.get("color_range") in ("pc", "tv"):
            color_args += ["-color_range", info.video["color_range"]]
        for key, flag in (("color_primaries", "-color_primaries"), ("color_transfer", "-color_trc"),
                          ("color_space", "-colorspace")):
            if info.color(key):
                color_args += [flag, info.color(key)]

        # ---- audio: every track decided on its own ----
        a_cfg = self.presets.get("audio", {})
        copy_codecs = set(a_cfg.get("copy_codecs", []))
        skip = {c.lower() for c in self.settings.get("audio", {}).get("skip_codecs", [])}
        a_maps, a_args, a_desc = [], [], []
        for s in info.audio:
            name = (s.get("codec_name") or "").lower()
            tag = (s.get("codec_tag_string") or "").lower()
            if not name or name == "none" or name in skip or tag in skip:
                msg = f"跳过音轨 #{s.get('index')}（{name or tag or '未知编码'}，FFmpeg 无法处理"
                msg += "，iPhone 空间音频）" if "apac" in (name, tag) else "）"
                rep.warning(f"{it.rel}: {msg}")
                res.notes.append(msg)
                continue
            k = len(a_maps)
            a_maps += ["-map", f"0:{s['index']}"]
            if name in copy_codecs:
                a_args += [f"-c:a:{k}", "copy"]
                a_desc.append(f"{name} 直接复制")
            else:
                a_args += [f"-c:a:{k}", a_cfg.get("fallback_codec", "aac"),
                           f"-b:a:{k}", a_cfg.get("fallback_bitrate", "320k")]
                a_desc.append(f"{name}→{a_cfg.get('fallback_codec', 'aac').upper()} {a_cfg.get('fallback_bitrate')}")

        v = info.video
        desc = (f"{v.get('codec_name')} {v.get('width')}x{v.get('height')} {info.pix_fmt} {info.fps:.2f}fps "
                f"{cls.type}（{cls.device_name or cls.device_code}，{it.when.source} {it.when.iso()}）"
                f" → {res.encoder}，音频 {', '.join(a_desc) or '无'}")
        rep.emit(FileStarted(idx, total, it.src, out_path, desc))
        for n in cls.notes:
            rep.info(f"  {n}")
        if cls.chroma in ("422", "444"):
            rep.info(f"  {cls.chroma} 素材 → 4:2:0 10-bit，质量加成 {bonus:+d}")
        if info.is_vfr:
            rep.info("  可变帧率：保留原始时间戳")

        comment = f"Original filename: {it.src.name}"
        cmd = [self.tools.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats",
               "-progress", "pipe:1", "-y", "-noautorotate", "-i", str(it.src)]
        if opt.test_seconds:
            cmd += ["-t", str(opt.test_seconds)]
        cmd += ["-map", f"0:{v['index']}"] + a_maps
        if vf:
            cmd += ["-vf", vf]
        cmd += v_args + color_args + a_args + ["-fps_mode", "passthrough", "-map_metadata", "0",
                                              "-metadata", f"comment={comment}"]
        for k in info.format_tags:                 # drop language variants like comment-eng
            if k.lower().startswith("comment-"):
                cmd += ["-metadata", f"{k}="]
        cmd += ["-movflags", "+faststart" + ("+use_metadata_tags" if self._ffmpeg_keys() else ""),
                "-f", CONTAINER_FORMAT[self.container], str(tmp_path)]

        expect = min(opt.test_seconds, info.duration) if opt.test_seconds and info.duration else info.duration
        t0 = monotonic()
        ok, err, cancelled = False, "", False
        try:
            code, err = self._run_ffmpeg(cmd, expect, idx)
            cancelled = self.cancel.cancelled
            ok = code == 0 and tmp_path.exists() and not cancelled
        except KeyboardInterrupt:
            cancelled = True
            self.cancel.cancel()
        finally:
            if not ok and tmp_path.exists():
                try:
                    tmp_path.unlink()          # never leave a half-written file behind
                except OSError:
                    pass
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
            rep.emit(FileFinished(idx, res))
            return res

        # ---- metadata (on the .partial file, so a final name always means a complete file) ----
        meta_cfg = self.settings.get("metadata", {})
        if self.et.available and meta_cfg.get("exiftool_copy", True):
            e = metadata.copy_tags(self.et, it.src, tmp_path, comment, meta_cfg.get("map_to_xmp", True))
            if e:
                rep.warning(f"  ExifTool 补写元数据失败：{e}")
                res.notes.append(f"ExifTool 失败：{e}")
        os.replace(tmp_path, out_path)
        metadata.set_file_times(out_path, it.stat)
        res.seconds = monotonic() - t0

        # ---- checks ----
        self._verify(it, out_path, expect, res)

        out_size = out_path.stat().st_size
        in_size = it.stat.st_size
        if opt.test_seconds and info.duration > opt.test_seconds:
            in_size = int(in_size * opt.test_seconds / info.duration)   # same segment, estimated
        res.in_size, res.out_size = in_size, out_size
        seg = "，同一片段估算" if opt.test_seconds else ""
        rep.success(f"  完成，用时 {_fmt_time(res.seconds)}：{_fmt_mb(in_size)} → {_fmt_mb(out_size)}"
                    f"（{out_size / in_size:.0%}{seg}）")

        status = DONE
        if out_size >= in_size:
            res.status = ST_LARGER
            if self.discard_larger and not opt.test_seconds:
                out_path.unlink()
                res.notes.append("比原文件大，已丢弃（--discard-larger）")
                rep.warning("  输出不比原文件小，已删除（--discard-larger），下次不会再压它。")
                status = DISCARDED_LARGER
            else:
                res.notes.append("输出不比原文件小，保留原文件可能更好")
                rep.warning("  输出不比原文件小，保留原文件可能更好。")
        if not opt.test_seconds:
            manifest.record(it.rel, it.stat.st_size, it.stat.st_mtime_ns, it.out_rel, status, self.settings_key,
                            {"encoder": res.encoder, "type": cls.type, "in_size": in_size,
                             "out_size": out_size if status == DONE else 0})
        rep.emit(FileFinished(idx, res))
        return res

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
        except KeyboardInterrupt:
            proc.kill()
            proc.wait()
            raise
        finally:
            self._proc = None
        reader.join(timeout=5)
        return proc.returncode, "".join(err_lines)

    # ------------------------------------------------------------------ checks
    def _verify(self, it: Item, out_path: Path, expect: float, res: FileResult):
        rep, info = self.rep, it.info
        try:
            data = ffprobe_json(self.tools.ffprobe, out_path)
        except ProbeError as e:
            rep.warning(f"  无法读取输出文件做检查：{e}")
            res.notes.append("输出无法 ffprobe")
            return
        ov = first_video_stream(data.get("streams", [])) or {}
        out_info = MediaInfo(out_path, 0, 0, 0, 0, to_float(data.get("format", {}).get("duration")),
                             data.get("format", {}).get("tags", {}) or {}, ov, [])

        def warn(msg: str):
            rep.warning("  " + msg)
            res.notes.append(msg)

        if expect > 0 and abs(out_info.duration - expect) > 1.5:
            warn(f"时长 {out_info.duration:.1f}s，应为 {expect:.1f}s，请检查")

        for key, label in (("color_primaries", "色域"), ("color_transfer", "传递函数"),
                           ("color_space", "矩阵"), ("color_range", "范围")):
            a, b = info.color(key), out_info.color(key)
            if a and a != b:
                warn(f"色彩标签不一致：{label} 源 {a} / 输出 {b or '无'}")

        if abs(((info.rotation - out_info.rotation) + 180) % 360 - 180) > 0.5:
            warn(f"旋转标记不一致：源 {info.rotation:g}° / 输出 {out_info.rotation:g}°")

        if info.mastering or info.content_light:
            # The output's HDR10 data may sit in the bitstream only -> read the first frame too.
            try:
                fr = ffprobe_json(self.tools.ffprobe, out_path,
                                  ["-select_streams", "v:0", "-read_intervals", "%+#1", "-show_frames",
                                   "-show_entries", "frame=side_data_list"])
                frames = fr.get("frames", [])
                out_info.frame_side_data = frames[0].get("side_data_list", []) if frames else []
            except ProbeError:
                pass
            if info.mastering and not out_info.mastering:
                warn("HDR10 母版显示元数据（mastering display）没有写进输出")
            if info.content_light and not out_info.content_light:
                warn("HDR10 MaxCLL/MaxFALL 没有写进输出")
            if (info.mastering and out_info.mastering) or (info.content_light and out_info.content_light):
                rep.info("  HDR10 元数据已保留")

        if info.dovi:
            if out_info.dovi:
                rep.info("  杜比视界配置已保留")
            else:
                warn(f"杜比视界层已丢失，按 {it.cls.base} 保留")

        # key metadata: capture time, GPS, make, model
        out_tags = self.et.read(out_path) if self.et.available else {}
        problems = metadata.compare(metadata.key_meta(info.exif, info.format_tags),
                                    metadata.key_meta(out_tags, out_info.format_tags))
        for p in problems:
            warn(f"元数据：{p}")

    # ------------------------------------------------------------------ summary
    def _log_summary(self, s: BatchSummary):
        rep = self.rep
        ok = [r for r in s.results if r.status in (ST_OK, ST_LARGER) and r.out_size]
        tin, tout = sum(r.in_size for r in ok), sum(r.out_size for r in ok)
        rep.info("")
        rep.info("=" * 46)
        rep.info(f"汇总：成功 {s.count(ST_OK)}，比原文件大 {s.count(ST_LARGER)}，跳过 {s.count(ST_SKIPPED)}，"
                 f"失败 {s.count(ST_FAILED)}" + ("（已中途停止）" if s.cancelled else ""))
        if tin:
            est = "（测试模式，按同一片段估算）" if s.test_mode else ""
            rep.info(f"本次：{_fmt_gb(tin)} → {_fmt_gb(tout)}，节省 {_fmt_gb(tin - tout)}（{1 - tout / tin:.0%}）{est}")
        else:
            rep.info("本次没有新压缩的文件。")
        n, ain, aout = s.totals
        if n and not s.test_mode:
            rep.info(f"累计：output 里已完成 {n} 个，{_fmt_gb(ain)} → {_fmt_gb(aout)}，"
                     f"共节省 {_fmt_gb(ain - aout)}（{1 - aout / ain:.0%}）")
        failed = [r.rel_source for r in s.results if r.status == ST_FAILED]
        if failed:
            rep.error("失败：" + "，".join(failed))
        rep.info(f"输出：{s.output_dir}")
        rep.info(f"清单：{s.report_csv}")
        rep.info("原文件没有被修改。删除任何东西之前请先检查结果。")
