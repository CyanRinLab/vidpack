"""Prediction runs: find the CQ of every file without compressing anything.

The search is the engine's own (BatchRunner._search_q: same samples, same bisection, same targets).
Nothing is written to the output folder; trial encodes live in temporary folders. Each finished file
becomes one history record (type 预测), which a later compression of the same file takes over instead
of searching again (see identity.py). A stopped or failed file leaves no record.
"""
from __future__ import annotations

import csv
import tempfile
import unicodedata
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import quality
from .config import logs_dir
from .events import (ST_CANCELLED, ST_FAILED, ST_OK, ST_SKIPPED, BatchFinished, BatchPlanned, BatchSummary,
                     FileFinished, FileStarted, PredictResult)
from .history import MODE_DEFAULT, MODE_EXACT, REC_PREDICT, ErrorLogSink
from .pipeline import BatchRunner, Item, JobOptions, Plan, _fmt_mb, _fmt_time
from .probe import MediaInfo, to_float

LONG_NOTE = "实际压缩时，整片校验可能再降 1～2 档"
REUSED = "沿用上次预测"
HEADS = ["文件", "相机", "分辨率", "时长", "预测 CQ", "卡住的段", "估算大小", "节省", "耗时", "说明"]


# ---------------------------------------------------------------------- pure helpers
def parse_bitrate(text: Any) -> float:
    """"320k" -> 320000.0"""
    s = str(text or "0").strip().lower()
    mult = 1000 if s.endswith("k") else 1_000_000 if s.endswith("m") else 1
    return to_float(s.rstrip("km")) * mult


def track_bitrate(s: Dict[str, Any]) -> float:
    """Bits per second of an audio track; worked out from the sample format for PCM without a value."""
    rate = to_float(s.get("bit_rate"))
    if not rate and str(s.get("codec_name") or "").startswith("pcm"):
        rate = (to_float(s.get("sample_rate")) * to_float(s.get("channels"))
                * to_float(s.get("bits_per_sample") or s.get("bits_per_raw_sample")))
    return rate


def regular_bytes(t: Optional[quality.Trial]) -> int:
    """Bytes of a trial's regular samples (the 校验点 is only there for the whole-file check)."""
    return sum(g.size for g in t.segments if g.kind != "校验点") if t else 0


def estimate_video_bytes(t: Optional[quality.Trial], segs: Sequence[quality.Segment], duration: float) -> int:
    """Bit rate of the chosen trial's samples x duration. The whole file as sample gives its real size."""
    secs = sum(g.length for g in segs if g.kind != "校验点")
    return round(regular_bytes(t) / secs * duration) if secs > 0 else 0


def scale_bytes(full: int, at: Optional[quality.Trial], to: Optional[quality.Trial]) -> int:
    """Size of a full encode at one q -> at another, by the ratio of their regular samples."""
    a, b = regular_bytes(at), regular_bytes(to)
    return round(full * b / a) if a and b else full


def _duration(sec: float) -> str:
    m, s = divmod(int(round(sec)), 60)
    return f"{m // 60}:{m % 60:02d}:{s:02d}" if m >= 60 else f"{m}:{s:02d}"


def table_rows(results: Sequence[PredictResult]) -> List[List[str]]:
    rows = []
    for r in results:
        est = _fmt_mb(r.out_size) if r.out_size else "—"
        saved = f"{1 - r.out_size / r.in_size:.0%}" if r.out_size and r.in_size else "—"
        rows.append([r.rel_source, r.camera or "—", r.resolution or "—", _duration(r.duration) if r.duration else "—",
                     str(r.quality) if r.quality is not None else "—", r.limit or "—", est, saved,
                     _duration(r.seconds), "；".join(x for x in [r.q_note, *r.notes] if x)])
    return rows


def _width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def text_table(heads: Sequence[str], rows: Sequence[Sequence[str]]) -> List[str]:
    ws = [max(_width(r[i]) for r in [heads, *rows]) for i in range(len(heads))]
    return ["  ".join(c + " " * (ws[i] - _width(c)) for i, c in enumerate(r)).rstrip() for r in [heads, *rows]]


# ---------------------------------------------------------------------- the run
class PredictRunner(BatchRunner):
    def __init__(self, options: JobOptions, *args, **kw):
        # Always searches; the exact way always includes the whole-file check.
        super().__init__(replace(options, predict_only=True, cq_mode="auto", manual_cq=None, test_seconds=0,
                                 full_check=options.full_check or options.exact_predict), *args, **kw)

    # ---- plan
    def _find_prediction(self, it: Item, mode: Optional[str] = None):
        if self.opt.force_predict:
            self._identify(it)
            return None
        if self.opt.exact_predict:          # an exact one answers it; a default one at least saves the search
            return super()._find_prediction(it, MODE_EXACT) or super()._find_prediction(it)
        return super()._find_prediction(it)

    def _complete(self, it: Item) -> bool:
        """The earlier prediction answers this run: nothing has to be measured."""
        p = it.pred
        return p is not None and (p.exact or not self.opt.exact_predict
                                  or not self.full_check_applies(it, {"segments": p.segments}))

    def describe_q(self, it: Item) -> str:
        w = self.q_word
        if it.q_plan == "copy":
            return f"会被跳过：{it.copy_reason}"
        if it.q_plan == "hdr":
            return f"HDR 不预测，预设 {w} {it.quality}"
        if it.q_plan == "short":
            return f"短于阈值，不预测，预设 {w} {it.quality}"
        if self._complete(it):
            return f"{REUSED}：{w} {it.pred.q}（{it.pred.made_at}）"
        if it.pred is not None:
            return f"沿用上次搜到的 {w} {it.pred.q}，只补整片校验"
        c = self.auto_cfg
        return f"搜索 {w} {c['lo']}～{c['hi']}" + ("，再完整编码做整片校验" if self.opt.exact_predict
                                                 and c["full_check"] and c["full_min"] <= it.info.duration
                                                 and not quality.whole_only(it.info.duration, c["seg"]) else "")

    # ---- run
    def run(self, plan: Optional[Plan] = None) -> BatchSummary:
        """Predict every file of the plan. Creates nothing in (or of) the output folder."""
        start = monotonic()
        if plan is None:
            in_dir, out_dir = self._resolve_dirs()
        else:
            in_dir, out_dir = plan.in_dir, plan.out_dir
        self.in_dir, self.out_dir = in_dir, out_dir
        sink = None if self.opt.dry_run else ErrorLogSink(self.history.err_path)
        if sink:
            self.rep.subscribe(sink)
        try:
            summary = self._run(in_dir, out_dir, plan)
        finally:
            if sink:
                self.rep.unsubscribe(sink)
        summary.seconds = monotonic() - start
        return summary

    def _run(self, in_dir: Path, out_dir: Path, plan: Optional[Plan]) -> BatchSummary:
        rep, opt = self.rep, self.opt
        rep.info("预测 CQ：不压缩，不写输出文件夹")
        rep.info(f"输入   : {in_dir}")
        rep.info(f"ffmpeg : {self.tools.ffmpeg} ({self.tools.ffmpeg_version})")
        if plan is None:
            plan = self._make_plan(in_dir, out_dir)
        else:
            for ev in plan.messages:
                rep.emit(ev)
        c, w = self.auto_cfg, self.q_word
        rep.info(f"预测   : {plan.backend_label} / {plan.preset_key}  {MODE_EXACT if opt.exact_predict else MODE_DEFAULT}，"
                 f"每段 VMAF 平均 ≥ {c['target_mean']:g} 且第{c['pct']:g}百分位 ≥ {c['target_p5']:g}，"
                 f"{self.min_text()}，范围 {c['lo']}～{c['hi']}" + ("  AQ 开" if self.aq_applied else ""))
        rep.info(f"VMAF   : {quality.vmaf_mode(self.tools.ffmpeg)}")
        todo = plan.to_encode
        rep.info(f"视频   : 共 {plan.total} 个" + (f"，无法读取 {len(plan.failed)} 个" if plan.failed else ""))
        rep.emit(BatchPlanned(plan.total, len(todo), 0))
        if opt.dry_run:
            for it in todo:
                rep.info(f"{it.rel}   [{it.cls.type}, {it.cls.device_code}, {self.describe_q(it)}]")
            return BatchSummary([], 0, out_dir, predict=True)

        cancelled = False
        for idx, it in enumerate(todo, 1):
            if self.cancel.cancelled:
                cancelled = True
                break
            try:
                it.result = self._predict_one(it, idx, len(todo))
            except KeyboardInterrupt:              # also Cancelled; the temporary folders are gone by now
                self.cancel.cancel()
                it.result = None
                cancelled = True
                rep.warning("已停止：正在预测的文件不写记录，临时文件已删除。")
                break
        results = [self._failed_result(it) if it.result.status == ST_FAILED and not isinstance(it.result, PredictResult)
                   else it.result for it in plan.items if it.result is not None]
        summary = BatchSummary(results, 0, out_dir, history_csv=self.history.csv_path, cancelled=cancelled,
                               input_dir=in_dir, predict=True)
        self._report(summary)
        rep.emit(BatchFinished(summary))
        return summary

    @staticmethod
    def _failed_result(it: Item) -> PredictResult:
        return PredictResult(it.src, it.rel, in_size=it.result.in_size, status=ST_FAILED, notes=it.result.notes)

    # ---- one file
    def _predict_one(self, it: Item, idx: int, total: int) -> PredictResult:
        rep, info, cls, w = self.rep, it.info, it.cls, self.q_word
        v = info.video
        res = PredictResult(it.src, it.rel, device=cls.device_code, hdr_type=cls.type, in_size=it.stat.st_size,
                            camera=cls.device_name or cls.device_code, duration=info.duration,
                            resolution=f"{v.get('width')}x{v.get('height')}")
        rep.emit(FileStarted(idx, total, it.src, Path("预测 CQ"),
                             f"{v.get('codec_name')} {res.resolution} {info.fps:.2f}fps {cls.type}"
                             f"（{res.camera}）  {self.describe_q(it)}"))
        if cls.manual_note:
            rep.info(f"  {cls.manual_note}")
            res.notes.append(cls.manual_note)
        t0 = monotonic()
        search, check = None, {}
        try:
            if it.q_plan != "auto":
                self._skip(it, res)
            elif self._complete(it):
                p = it.pred
                res.quality, res.out_size, res.limit, res.reused = p.q, p.est_bytes, p.limit, True
                res.q_note = REUSED + (f"（{MODE_EXACT}）" if p.exact else "")
                if not p.reached:
                    res.notes.append("未达标，用范围下限")
            else:
                search, check = self._measure(it, idx, res)
        except Exception as e:                     # only this file fails, the others go on
            res.status, res.quality, res.out_size = ST_FAILED, None, 0
            res.seconds = monotonic() - t0
            res.notes = [f"预测失败：{e}"]
            rep.error(f"  预测失败，不写记录：{e}")
            rep.emit(FileFinished(idx, res))
            return res
        if self.cancel.cancelled:                  # stopped at the very end: not complete, no record
            raise KeyboardInterrupt
        res.seconds = monotonic() - t0
        if it.q_plan == "auto" and self.limit_hit(res.quality):
            res.notes.append(f"撞{self.limit_hit(res.quality)}")
        if it.q_plan == "auto" and not self.opt.exact_predict and not (it.pred and it.pred.exact) \
                and self.full_check_applies(it, check or {"segments": it.pred.segments}):
            res.notes.append(LONG_NOTE)
        if not res.reused:
            self._record(it, res, search, check, extra=dict(
                record_type=REC_PREDICT, predict_mode=MODE_EXACT if self.opt.exact_predict else MODE_DEFAULT,
                est_bytes=res.out_size or None, out_bytes=None, ratio=None, output=None, status=ST_OK,
                limit_segment=res.limit or None, notes="；".join(x for x in [res.q_note, *res.notes] if x)))
        size = f"，估算 {_fmt_mb(res.in_size)} → {_fmt_mb(res.out_size)}" if res.out_size else ""
        rep.success(f"  {res.q_note + '：' if res.q_note else ''}{w} {res.quality}{size}，用时 {_fmt_time(res.seconds)}"
                    if res.quality is not None else f"  {res.q_note}")
        rep.emit(FileFinished(idx, res))
        return res

    def _skip(self, it: Item, res: PredictResult):
        """Files that are never searched: say why, show what a compression would do."""
        res.status = ST_SKIPPED
        if it.q_plan == "copy":
            res.q_note, res.out_size = "会被跳过", it.stat.st_size
            res.notes.append(f"{it.copy_reason}，压缩时直接复制原片")
        else:
            res.quality = it.quality
            res.q_note = "HDR 不预测" if it.q_plan == "hdr" else "短于阈值，不预测"
            res.notes.append(f"显示的是预设 {self.q_word}")

    def _measure(self, it: Item, idx: int, res: PredictResult) -> Tuple[Any, Dict[str, Any]]:
        """Search (or take the search of an earlier default prediction), then the exact part if asked."""
        info, c, w = it.info, self.auto_cfg, self.q_word
        gop = max(1, round(info.fps * self.presets.get("gop_seconds", 2)))
        color_args = self._color_args(info)
        check: Dict[str, Any] = {"gop": gop, "color_args": color_args}
        if it.pred is not None:
            p = it.pred
            search = quality.SearchResult(p.q, p.reached, p.trials, target_mean=c["target_mean"],
                                          target_low=c["target_p5"])
            check.update(segments=p.segments, limit=p.limit)
            self.rep.info(f"  沿用 {p.made_at} 搜到的 {w} {p.q}，不重新搜索")
        else:
            search, segs, secs, _ = self._search_q(it, gop, color_args, keep_whole=False)
            check.update(segments=segs, search_seconds=secs, limit=self._limit_text(search))
        check["search_trials"] = search.trials
        chosen = next((t for t in search.trials if t.q == search.q), None)
        bt = search.best_trial
        check["worst"] = bt.worst(3) if bt else []
        res.quality, res.limit = search.q, check["limit"].replace("卡住的：", "")
        if not search.reached:
            res.notes.append(f"未达标：范围内没有每段都达标的 {w}，用范围下限")
        video = estimate_video_bytes(chosen, check["segments"], info.duration)
        if self.opt.exact_predict and self.full_check_applies(it, check):
            video = self._exact(it, idx, res, check, chosen)
        res.out_size = video + self._audio_bytes(info) if video else 0
        return search, check

    def _exact(self, it: Item, idx: int, res: PredictResult, check: Dict[str, Any],
               chosen: Optional[quality.Trial]) -> int:
        """Encode the whole video once into a temporary folder and run the whole-file check with its
        step-down on it. Sets res.quality to the final q; returns the estimated video size."""
        q0 = res.quality
        with tempfile.TemporaryDirectory(prefix="vidpack_predict_") as work:
            tmp = Path(work) / "full.mp4"
            vf = self.filters.build(it.info, it.cls)
            cmd = [self.tools.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats",
                   "-progress", "pipe:1", "-y", "-noautorotate", "-i", str(it.src),
                   "-map", f"0:{it.info.video['index']}", *(["-vf", vf] if vf else []),
                   *[str(a).format(q=q0, gop=check["gop"]) for a in self.template(it)], *check["color_args"],
                   "-an", "-sn", "-dn", "-fps_mode", "passthrough", "-f", "mp4", str(tmp)]
            self.rep.info(f"  精确预测：用 {self.q_word} {q0} 完整编码一次（临时文件，之后删除）")
            code, err = self._run_ffmpeg(cmd, it.info.duration, idx)
            if self.cancel.cancelled:
                raise KeyboardInterrupt
            if code != 0 or not tmp.exists():
                raise RuntimeError("完整编码失败：" + (quality.first_error(err) or f"exit {code}"))
            size = tmp.stat().st_size
            new_q = self._full_check(it, tmp, res, check)
        if self.cancel.cancelled:                   # _full_check only notes a stop
            raise KeyboardInterrupt
        if "full" not in check or ("trigger" in check and "steps" not in check):
            raise RuntimeError("整片校验没有完成")
        if new_q is None:
            return size
        res.quality = new_q
        res.limit += f"；整片校验 {q0}→{new_q}"
        return scale_bytes(size, chosen, next((t for t in check["down_trials"] if t.q == new_q), None))

    def _audio_bytes(self, info: MediaInfo) -> int:
        """What the audio will take: copied tracks at their own bit rate, converted ones at the preset's."""
        fallback = parse_bitrate(self.presets.get("audio", {}).get("fallback_bitrate", "320k"))
        bps = sum(track_bitrate(s) if action == "copy" else fallback
                  for s, _, _, action in self._audio_plan(info) if action in ("copy", "encode"))
        return round(bps * info.duration / 8)

    # ---- report
    def _report(self, s: BatchSummary):
        rep = self.rep
        rep.info("")
        rep.info("=" * 46)
        n_reused = sum(1 for r in s.results if r.reused)
        rep.info(f"预测汇总：预测 {s.count(ST_OK)} 个" + (f"（其中{REUSED} {n_reused} 个）" if n_reused else "")
                 + f"，跳过 {s.count(ST_SKIPPED)}，失败 {s.count(ST_FAILED)}" + ("（已中途停止）" if s.cancelled else ""))
        if not s.results:
            return
        rows = table_rows(s.results)
        s.table = (HEADS, rows)
        for line in text_table(HEADS, rows):
            rep.info("  " + line)
        done = [r for r in s.results if r.out_size]
        tin, tout = sum(r.in_size for r in done), sum(r.out_size for r in done)
        if tin:
            rep.info(f"估算合计：{_fmt_mb(tin)} → {_fmt_mb(tout)}，节省 {1 - tout / tin:.0%}")
        folder = logs_dir(self.settings) / "predictions"
        path = folder / f"predict_{datetime.now():%Y%m%d_%H%M%S}.csv"      # run time, never a capture time
        try:
            folder.mkdir(parents=True, exist_ok=True)
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                csv.writer(fh).writerows([HEADS, *rows])
            s.report = path
            rep.info(f"汇总表：{path}")
        except OSError as e:
            rep.warning(f"汇总表没能写入：{e}")
        rep.info("没有生成任何压缩文件，原文件没有被修改。")


def make_runner(options: JobOptions, *args, **kw) -> BatchRunner:
    """The runner for these options: a prediction or a normal compression."""
    return (PredictRunner if options.predict_only else BatchRunner)(options, *args, **kw)
