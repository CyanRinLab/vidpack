"""Central history in logs/: one record per processed video.

    logs/vidpack_history.sqlite   for analysis / machine learning later (tables: videos, trials)
    logs/vidpack_history.csv      the same records, appended, UTF-8 with BOM for Excel
    logs/vidpack_errors.log       warnings and errors only

Never committed (logs/ is in .gitignore). The resume manifests (logs/manifests/, see manifest.py)
answer "what is done", this answers "what happened".
"""
from __future__ import annotations

import csv
import math
import re
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .events import ERROR, WARNING, Event, FileStarted, LogEvent
from .tools import NO_WINDOW

DB_NAME, CSV_NAME, ERR_NAME = "vidpack_history.sqlite", "vidpack_history.csv", "vidpack_errors.log"
MIN_CLASS_SAMPLES = 5

# (column, CSV header). The order is the CSV column order.
COLUMNS: List[Tuple[str, str]] = [
    ("processed_at", "处理时间"), ("source", "原文件"), ("output", "输出文件名"),
    ("camera", "相机"), ("iso", "ISO"), ("iso_band", "ISO区间"),
    ("width", "宽"), ("height", "高"), ("res_class", "分辨率档"), ("fps", "帧率"), ("duration_s", "时长(秒)"),
    ("hdr_type", "HDR类型"), ("src_codec", "原编码格式"), ("bit_depth", "位深"), ("chroma", "色度采样"),
    ("src_kbps", "原码率(kbps)"), ("src_bytes", "原大小(字节)"), ("src_bpp", "源bpp"),
    ("encoder", "编码器"), ("preset", "预设"), ("base_q", "基准CQ"), ("offset", "偏移"), ("final_q", "实际CQ"),
    ("q_source", "CQ来源"), ("aq", "AQ"), ("auto_cq", "自动寻找CQ"),
    ("target_mean", "目标VMAF平均"), ("target_p5", "目标第5百分位"),
    ("segments", "样片(种类@位置)"), ("search_seconds", "自动寻找耗时(秒)"),
    ("trial_count", "试编码次数"), ("trials", "试编码(CQ 达标与否 [各段 平均/第5百分位])"),
    ("best_trial_mean", "试过最好VMAF平均"), ("best_trial_low", "试过最好第5百分位"),
    ("limit_segment", "卡住的片段"), ("worst_frames", "样片最低3帧(分数@原片时间)"),
    ("needs_eye_check", "需肉眼检查"),
    ("full_mean", "整片校验VMAF平均"), ("full_p5", "整片校验第5百分位"),
    ("full_worst", "整片校验最低3帧(分数@原片时间)"), ("full_seconds", "整片校验耗时(秒)"),
    ("check_trigger", "整片校验触发(时间、低分帧占比)"), ("check_q_before", "降档前CQ"), ("check_steps", "降了几档"),
    ("out_bytes", "输出大小(字节)"), ("ratio", "压缩率"), ("seconds", "耗时(秒)"),
    ("status", "状态"), ("test_seconds", "测试秒数"), ("notes", "备注"),
    ("vidpack_version", "vidpack版本"), ("ffmpeg_version", "FFmpeg版本"), ("gpu", "显卡"), ("driver", "显卡驱动"),
    ("class_key", "素材类别"),
    ("record_type", "记录类型"), ("predict_mode", "预测方式"), ("est_bytes", "估算输出大小(字节)"),
    ("fingerprint", "文件指纹"), ("settings_hash", "设置哈希"),
    ("type_source", "类型来源"), ("auto_type", "自动识别类型"),
    ("out_chroma", "输出色度"),
    ("cq_mode", "CQ模式"), ("manual_cq", "手动CQ"), ("auto_lo", "自动搜索下限"), ("auto_hi", "自动搜索上限"),
    ("limit_hit", "撞限"), ("search_version", "搜索版本"),
    ("record_id", "记录编号"), ("tag", "处理标签"),
]
REC_ENCODE, REC_PREDICT = "压缩", "预测"          # record_type; records of older versions have none = 压缩
MODE_DEFAULT, MODE_EXACT = "默认", "精确"         # predict_mode
TOP, BOTTOM = "上限", "下限"                      # limit_hit
SEARCHED = ("auto", "predicted")                  # q_source: a CQ that a successful search found
INT_COLS = {"manual_cq", "auto_lo", "auto_hi", "search_version",
            "est_bytes", "check_q_before", "check_steps", "iso", "bit_depth", "width", "height", "src_kbps", "src_bytes", "base_q", "offset", "final_q", "trial_count",
            "out_bytes", "aq", "auto_cq", "test_seconds"}
REAL_COLS = {"src_bpp", "fps", "duration_s", "target_mean", "target_p5", "best_trial_mean", "best_trial_low",
             "ratio", "seconds", "search_seconds", "full_mean", "full_p5", "full_seconds"}


# ---------------------------------------------------------------------- classes
def iso_band(iso: Optional[int]) -> str:
    if not iso:
        return "ISO未知"
    return "≤400" if iso <= 400 else "400~1600" if iso <= 1600 else ">1600"


def res_class(width: int, height: int) -> str:
    """By the short side, so portrait phone video lands in the same class as landscape."""
    short = min(width or 0, height or 0)
    for edge, name in ((2000, "2160p+"), (1300, "1440p"), (1000, "1080p"), (700, "720p")):
        if short >= edge:
            return name
    return "SD"


def fps_class(fps: float) -> str:
    return f"{int(round(fps or 0))}fps"


def class_key(camera: str, iso: Optional[int], width: int, height: int, fps: float, hdr: str, chroma: str) -> str:
    return " | ".join([camera or "未知设备", iso_band(iso), res_class(width, height), fps_class(fps),
                       hdr or "SDR", chroma or "?"])


def read_iso(exif: Dict[str, Any]) -> Optional[int]:
    """Real ISO from ExifTool tags, or None. Canon video writes ISO 0 under auto ISO: unknown."""
    for name in ("ISO", "ISOSpeed", "RecommendedExposureIndex", "PhotographicSensitivity", "ISOSetting"):
        for k, v in exif.items():
            if k.split(":", 1)[-1] == name:
                try:
                    n = int(float(str(v).split()[0]))
                except (ValueError, IndexError):
                    continue
                if n > 0:
                    return n
    return None


# ---------------------------------------------------------------------- environment
_env: Dict[str, str] = {}


def gpu_info() -> Tuple[str, str]:
    """(GPU name, driver version) from nvidia-smi, or ("", "")."""
    if "gpu" not in _env:
        try:
            r = subprocess.run(["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"],
                               capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW)
            name, _, drv = (r.stdout.strip().splitlines() or [""])[0].partition(",")
            _env["gpu"], _env["driver"] = name.strip(), drv.strip()
        except Exception:
            _env["gpu"], _env["driver"] = "", ""
    return _env["gpu"], _env["driver"]


# ---------------------------------------------------------------------- store
@dataclass
class ClassStats:
    class_key: str
    preset: str
    aq: int                # 0 / 1; -1 = AQ on and off pooled
    files: int             # all finished records of this class
    searched: int          # records whose CQ came from a successful search
    mean_q: Optional[float]
    std_q: Optional[float]
    mean_ratio: Optional[float]
    top_hits: int = 0      # searched records that ended on the upper / lower limit of their range:
    bottom_hits: int = 0   # the best CQ may lie beyond it


class History:
    def __init__(self, logs_dir: Path):
        self.dir = Path(logs_dir)
        self.db_path = self.dir / DB_NAME
        self.csv_path = self.dir / CSV_NAME
        self.err_path = self.dir / ERR_NAME

    # ---- writing
    def _connect(self) -> sqlite3.Connection:
        self.dir.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self.db_path))
        cols = ", ".join(f"{c} {'INTEGER' if c in INT_COLS else 'REAL' if c in REAL_COLS else 'TEXT'}"
                         for c, _ in COLUMNS)
        con.execute(f"CREATE TABLE IF NOT EXISTS videos (id INTEGER PRIMARY KEY AUTOINCREMENT, {cols})")
        have = {r[1] for r in con.execute("PRAGMA table_info(videos)")}
        for c, _ in COLUMNS:                               # columns added by later versions
            if c not in have:
                con.execute(f"ALTER TABLE videos ADD COLUMN {c}")
        con.execute("CREATE TABLE IF NOT EXISTS trials (video_id INTEGER REFERENCES videos(id), "
                    "q INTEGER, vmaf_mean REAL, vmaf_low REAL, sample_bytes INTEGER, seconds REAL)")
        con.execute("CREATE TABLE IF NOT EXISTS trial_segments (video_id INTEGER REFERENCES videos(id), "
                    "q INTEGER, kind TEXT, start_s REAL, vmaf_mean REAL, vmaf_low REAL, vmaf_min REAL, "
                    "sample_bytes INTEGER)")
        if "sample_bytes" not in {r[1] for r in con.execute("PRAGMA table_info(trial_segments)")}:
            con.execute("ALTER TABLE trial_segments ADD COLUMN sample_bytes INTEGER")
        return con

    def add(self, record: Dict[str, Any], trials: Iterable[Dict[str, Any]] = ()):
        trials = list(trials)
        rec = {c: record.get(c) for c, _ in COLUMNS}
        rec["processed_at"] = rec["processed_at"] or datetime.now().isoformat(timespec="seconds")
        rec["record_type"] = rec["record_type"] or REC_ENCODE
        rec["trial_count"] = len(trials)
        rec["trials"] = "; ".join(_trial_text(t) for t in trials)
        con = self._connect()
        try:
            cur = con.execute(f"INSERT INTO videos ({', '.join(rec)}) VALUES ({', '.join('?' * len(rec))})",
                              list(rec.values()))
            vid = cur.lastrowid
            con.executemany("INSERT INTO trials VALUES (?, ?, ?, ?, ?, ?)",
                            [(vid, t["q"], t["vmaf_mean"], t["vmaf_low"], t["sample_bytes"], t.get("seconds"))
                             for t in trials])
            con.executemany("INSERT INTO trial_segments (video_id, q, kind, start_s, vmaf_mean, vmaf_low, vmaf_min, "
                            "sample_bytes) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            [(vid, t["q"], g["kind"], g["start"], g["vmaf_mean"], g["vmaf_low"], g.get("vmaf_min"),
                              g.get("sample_bytes")) for t in trials for g in t.get("segments") or []])
            con.commit()
        finally:
            con.close()
        self._append_csv(rec)

    def _append_csv(self, rec: Dict[str, Any]):
        header = [h for _, h in COLUMNS]
        if self.csv_path.exists():
            with open(self.csv_path, encoding="utf-8-sig", newline="") as fh:
                first = next(csv.reader(fh), [])
            if first != header:                            # columns changed in a new version: start a new file
                old = self.csv_path.with_name(f"vidpack_history_old_{datetime.now():%Y%m%d_%H%M%S}.csv")
                self.csv_path.replace(old)
        new = not self.csv_path.exists()
        with open(self.csv_path, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(header)
            w.writerow(["" if rec[c] is None else _csv_value(c, rec[c]) for c, _ in COLUMNS])

    # ---- reading
    def rows(self) -> List[Dict[str, Any]]:
        if not self.db_path.exists():
            return []
        con = self._connect()
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute("SELECT * FROM videos ORDER BY id")]
        finally:
            con.close()

    def prediction(self, fingerprint: Optional[str], settings_hash: str, ffmpeg_version: str,
                   mode: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """The latest searched prediction of exactly this file, these settings and this FFmpeg, or None.
        mode: only predictions made that way (默认 / 精确)."""
        if not fingerprint or not self.db_path.exists():
            return None
        sql = ("SELECT * FROM videos WHERE record_type = ? AND fingerprint = ? AND settings_hash = ? "
               "AND ffmpeg_version = ? AND final_q IS NOT NULL AND q_source IN ('auto', 'auto_not_reached')")
        args = [REC_PREDICT, fingerprint, settings_hash, ffmpeg_version]
        if mode:
            sql += " AND predict_mode = ?"
            args.append(mode)
        con = self._connect()
        con.row_factory = sqlite3.Row
        try:
            r = con.execute(sql + " ORDER BY id DESC LIMIT 1", args).fetchone()
            return dict(r) if r else None
        finally:
            con.close()

    def trials_of(self, video_id: int) -> List[Dict[str, Any]]:
        """The trials of one record as add() got them (one entry per q, segments in their order)."""
        con = self._connect()
        con.row_factory = sqlite3.Row
        try:
            out: Dict[int, Dict[str, Any]] = {}
            for r in con.execute("SELECT * FROM trials WHERE video_id = ? ORDER BY rowid", (video_id,)):
                out.setdefault(r["q"], dict(r, segments={}))
            for r in con.execute("SELECT * FROM trial_segments WHERE video_id = ? ORDER BY rowid", (video_id,)):
                if r["q"] in out:
                    out[r["q"]]["segments"].setdefault(r["kind"], dict(r))
            return [dict(t, segments=list(t["segments"].values())) for t in out.values()]
        finally:
            con.close()

    def _finished(self, predictions: bool = False) -> List[Dict[str, Any]]:
        """Finished compressions (test runs and failures left out); predictions=True adds predictions."""
        return [r for r in self.rows()
                if not r.get("test_seconds") and r.get("status") in ("成功", "比原文件大")
                and (predictions or r.get("record_type") != REC_PREDICT)]

    @staticmethod
    def _stats(key: Tuple, rs: List[Dict[str, Any]]) -> "ClassStats":
        qs = [r["final_q"] for r in rs if r.get("q_source") in SEARCHED]
        hits = [_limit_hit(r) for r in rs]
        ratios = [r["ratio"] for r in rs if r.get("ratio") and r.get("q_source") != "copy"]
        mean = sum(qs) / len(qs) if qs else None
        std = math.sqrt(sum((q - mean) ** 2 for q in qs) / len(qs)) if qs else None
        ck, preset, aq = key
        return ClassStats(ck, preset, aq, len(rs), len(qs), mean, std,
                          sum(ratios) / len(ratios) if ratios else None, hits.count(TOP), hits.count(BOTTOM))

    def class_stats(self) -> List["ClassStats"]:
        """Fine cells: per (class, preset, AQ). Test runs and failures are left out."""
        groups: Dict[Tuple[str, str, int], List[Dict[str, Any]]] = {}
        for r in self._finished():
            groups.setdefault((r["class_key"], r["preset"], int(r.get("aq") or 0)), []).append(r)
        return [self._stats(k, rs) for k, rs in sorted(groups.items())]

    def class_merged(self) -> List["ClassStats"]:
        """Per material class and preset, AQ on and off pooled (aq = -1). Used for suggestions and
        for the auto CQ start point. Presets stay apart: CQ / CRF values of different encoders differ."""
        groups: Dict[Tuple[str, str, int], List[Dict[str, Any]]] = {}
        for r in self._finished():
            groups.setdefault((r["class_key"], r["preset"], -1), []).append(r)
        return [self._stats(k, rs) for k, rs in sorted(groups.items())]

    def chosen_qs(self, target_mean: float, target_p5: float) -> Dict[Tuple[str, str], List[int]]:
        """Auto-searched q values that reached the target, per (class, preset), from finished runs and
        predictions with the same targets (AQ on and off pooled, like class_merged). The same file counts
        once (its latest search); a compression that took over a predicted CQ is not a search of its own."""
        latest: Dict[Any, Dict[str, Any]] = {}
        for r in self._finished(predictions=True):
            if r.get("q_source") != "auto" or r.get("final_q") is None:
                continue
            if r.get("target_mean") != target_mean or r.get("target_p5") != target_p5:
                continue
            fp = r.get("fingerprint")
            latest[(fp, r["preset"]) if fp else r["id"]] = r       # records of older versions have no fingerprint
        out: Dict[Tuple[str, str], List[int]] = {}
        for r in latest.values():
            out.setdefault((r["class_key"], r["preset"]), []).append(int(r["final_q"]))
        return out

    def start_point(self, ck: str, preset: str, aq: bool = False) -> Optional["ClassStats"]:
        """Merged stats of this class once it has MIN_CLASS_SAMPLES searched results, else None."""
        for s in self.class_merged():
            if s.class_key == ck and s.preset == preset and s.searched >= MIN_CLASS_SAMPLES:
                return s
        return None


def _limit_hit(r: Dict[str, Any]) -> Optional[str]:
    """Older versions had no column for it, but wrote the upper limit in words."""
    if r.get("limit_hit") or r.get("search_version"):
        return r.get("limit_hit")
    top = "已到范围上限" in (r.get("limit_segment") or "") and not r.get("check_steps")
    return TOP if top and r.get("q_source") in SEARCHED else None


def _trial_text(t: Dict[str, Any]) -> str:
    """"31 未达标 [均匀1 95.10/92.00, 最暗 92.80/89.20, ...]"; without segments the old pooled form."""
    segs = t.get("segments") or []
    if not segs:
        return f"{t['q']}:{t['vmaf_mean']:.2f}/{t['vmaf_low']:.2f}/{t['sample_bytes'] / 2**20:.1f}MiB"
    ok = "达标" if t.get("passed") else "未达标"
    return f"{t['q']} {ok} [" + ", ".join(f"{g['kind']} {g['vmaf_mean']:.2f}/{g['vmaf_low']:.2f}" for g in segs) + "]"


def _csv_value(col: str, v: Any) -> Any:
    if col == "ratio" and isinstance(v, float):
        return f"{v:.1%}"
    if isinstance(v, float):
        if col == "src_bpp":
            return f"{v:.4f}"
        return f"{v:.2f}" if col not in ("fps",) else f"{v:.3f}".rstrip("0").rstrip(".")
    return v


class ErrorLogSink:
    """Appends warnings and errors (with the file being processed) to logs/vidpack_errors.log."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.current = ""

    def __call__(self, ev: Event):
        if isinstance(ev, FileStarted):
            self.current = str(ev.source)
            return
        if isinstance(ev, LogEvent) and ev.level in (WARNING, ERROR):
            msg = re.sub(r"\s+", " ", ev.message.strip())
            where = f" [{self.current}]" if self.current and self.current not in msg else ""
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} "
                             f"{'错误' if ev.level == ERROR else '警告'}{where} {msg}\n")
            except OSError:
                pass                      # the message is on screen; a log problem must not stop the batch
