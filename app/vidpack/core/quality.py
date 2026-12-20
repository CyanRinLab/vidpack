"""Picture-quality measurement and quality-value search, shared by the engine (automatic CQ)
and tools/tuning/tune.py (research). Standard library only.

VMAF is computed with FFmpeg's libvmaf on the CPU (libvmaf_cuda is used when the FFmpeg
build has it). Frames are paired by frame number, not timestamp, so variable-frame-rate
footage and samples cut with -ss line up as long as both sides are decoded the same way.
"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .tools import run

DEFAULT_MODEL = "vmaf_v0.6.1"


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile (pct 0..100). 0.0 for an empty list."""
    v = sorted(values)
    if not v:
        return 0.0
    k = (len(v) - 1) * pct / 100
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def first_error(stderr: str) -> str:
    """First FFmpeg error line without the '[enc @ 0x...]' prefix: that is where the cause is."""
    for line in (stderr or "").strip().splitlines():
        line = re.sub(r"^(\[[^\]]*\]\s*)+", "", line).strip()
        if line:
            return line
    return ""


_cuda_cache: Dict[str, bool] = {}


def has_vmaf_cuda(ffmpeg: str) -> bool:
    if ffmpeg not in _cuda_cache:
        out = run([ffmpeg, "-hide_banner", "-filters"]).stdout or ""
        _cuda_cache[ffmpeg] = bool(re.search(r"^\s*\S+\s+libvmaf_cuda\s", out, re.M))
    return _cuda_cache[ffmpeg]


@dataclass
class VmafResult:
    frames: List[float]
    numbers: List[int] = field(default_factory=list)   # frame number of each score (with n_subsample: 0, 5, 10 ...)

    @property
    def mean(self) -> float:
        return sum(self.frames) / len(self.frames) if self.frames else 0.0

    def low(self, pct: float) -> float:
        return percentile(self.frames, pct)

    def worst(self, n: int = 3) -> List[Tuple[int, float]]:
        """(frame number, score) of the n lowest frames, lowest first."""
        nums = self.numbers if len(self.numbers) == len(self.frames) else list(range(len(self.frames)))
        return sorted(zip(nums, self.frames), key=lambda x: x[1])[:n]


def vmaf(ffmpeg: str, dist: Path, ref: Path, workdir: Path, *, ref_args: Sequence[str] = (),
         dist_args: Sequence[str] = (), model: str = DEFAULT_MODEL, threads: int = 0,
         scale_height: Optional[int] = None, tag: str = "", use_cuda: bool = True, subsample: int = 1,
         cancel=None) -> VmafResult:
    """Per-frame VMAF of `dist` against `ref`.

    ref_args / dist_args go before each -i (e.g. ["-ss", "12", "-t", "4"] to compare a segment
    of a long source). scale_height: scale both sides down to this height first when they are
    taller (4K -> 1080p: the model is trained at 1080p, and it is ~4x faster).
    subsample: score only every n-th frame (libvmaf n_subsample); both videos are still decoded whole.
    """
    threads = threads or os.cpu_count() or 4
    log = f"vmaf_{tag or dist.stem}.json"
    scale = f",scale=-2:'min({scale_height},ih)':flags=bicubic" if scale_height else ""
    sub = f":n_subsample={int(subsample)}" if subsample and subsample > 1 else ""
    inputs = ["-noautorotate", *dist_args, "-i", str(dist), "-noautorotate", *ref_args, "-i", str(ref)]
    graphs = []
    if use_cuda and has_vmaf_cuda(ffmpeg):        # GPU VMAF when the build has it; CPU otherwise
        prep = f"setpts=N/(FRAME_RATE*TB){scale},format=yuv420p,hwupload_cuda"
        graphs.append(f"[0:v]{prep}[d];[1:v]{prep}[r];"
                      f"[d][r]libvmaf_cuda=log_fmt=json:log_path={log}:shortest=1{sub}")
    prep = f"setpts=N/(FRAME_RATE*TB){scale},format=yuv420p10le"
    graphs.append(f"[0:v]{prep}[d];[1:v]{prep}[r];"
                  f"[d][r]libvmaf=model=version={model}:log_fmt=json:log_path={log}:n_threads={threads}"
                  f":shortest=1{sub}")
    r = None
    for graph in graphs:
        cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error"]
        if "hwupload_cuda" in graph:
            cmd += ["-init_hw_device", "cuda"]
        cmd += [*inputs, "-lavfi", graph, "-f", "null", "-"]
        r = run(cmd, cancel=cancel, cwd=str(workdir))  # relative log path: avoids escaping "C:" in the filter string
        if r.returncode == 0:
            break
    if r.returncode != 0:
        raise RuntimeError("VMAF 失败：" + (first_error(r.stderr) or f"exit {r.returncode}"))
    path = Path(workdir) / log
    data = json.loads(path.read_text(encoding="utf-8"))
    try:
        path.unlink()
    except OSError:
        pass
    fr = data.get("frames", [])
    return VmafResult([f["metrics"]["vmaf"] for f in fr], [int(f.get("frameNum", i)) for i, f in enumerate(fr)])


# ---------------------------------------------------------------------- searches
def bisect_max_q(test: Callable[[int], bool], lo: int, hi: int) -> Optional[int]:
    """Largest q in [lo, hi] for which test(q) is True, assuming quality falls as q rises.
    Plain bisection: used by the tuning tool, where thoroughness beats speed."""
    if not test(lo):
        return None
    best = lo
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if test(mid):
            lo, best = mid, mid
        else:
            hi = mid - 1
    return best


@dataclass
class Segment:
    kind: str                  # 均匀1 / 均匀2 / 均匀3 / 最复杂 / 最暗 / 整片
    start: float               # seconds into the source
    length: float              # seconds; for 整片 the whole duration


@dataclass
class SegResult:
    kind: str
    start: float
    mean: float
    low: float                 # the chosen percentile (5th) of this segment's frames
    worst: List[Tuple[float, float]] = field(default_factory=list)   # (source second, score), lowest first

    def margin(self, target_mean: float, target_low: float) -> float:
        return min(self.mean - target_mean, self.low - target_low)

    def short(self, pct: float = 5) -> str:
        return f"{self.kind} {self.mean:.2f}/{self.low:.2f}"


@dataclass
class Trial:
    q: int
    mean: float                # all segments' frames together (for the records); the decision is per segment
    low: float
    size: int = 0              # bytes of the encoded samples
    seconds: float = 0.0
    segments: List[SegResult] = field(default_factory=list)

    def margin(self, target_mean: float, target_low: float) -> float:
        """>= 0 means the target is met BY EVERY SEGMENT: the smallest distance to it over all of them."""
        if self.segments:
            return min(s.margin(target_mean, target_low) for s in self.segments)
        return min(self.mean - target_mean, self.low - target_low)

    def limiting(self, target_mean: float, target_low: float) -> Optional[SegResult]:
        """The segment furthest below (or closest to) the target."""
        return min(self.segments, key=lambda s: s.margin(target_mean, target_low)) if self.segments else None

    def worst(self, n: int = 3) -> List[Tuple[float, float]]:
        """(source second, score) of the n lowest frames over all segments."""
        return sorted((w for s in self.segments for w in s.worst), key=lambda x: x[1])[:n]


@dataclass
class SearchResult:
    q: int                     # quality value to use
    reached: bool              # False: nothing in the range met the target, q = range minimum
    trials: List[Trial] = field(default_factory=list)   # in the order they were measured
    limit: Optional[SegResult] = None   # the segment that kept q from going higher (None: top of the range)
    limit_q: Optional[int] = None       # the q at which `limit` was measured
    target_mean: float = 0.0
    target_low: float = 0.0

    @property
    def best_trial(self) -> Optional[Trial]:
        """reached: the chosen trial. Otherwise the trial that came closest to the target."""
        if not self.trials:
            return None
        if self.reached:
            return next(t for t in self.trials if t.q == self.q)
        return max(self.trials, key=lambda t: t.margin(self.target_mean, self.target_low))


def bisect_search(measure: Callable[[int], Trial], lo: int, hi: int,
                  target_mean: float, target_low: float) -> SearchResult:
    """Largest q in [lo, hi] whose trial meets the target in every segment.

    Bisection between the highest q known to pass and the lowest q known to fail, starting from the
    middle of the range, until both neighbours are measured: q passed and q+1 failed (or q is the top
    of the range, or the bottom of the range failed). Every step is a real encode + VMAF; nothing is
    interpolated. Assumes quality falls as q rises. 24-36 takes at most 4 trials.
    """
    lo, hi = min(lo, hi), max(lo, hi)
    trials: Dict[int, Trial] = {}
    order: List[Trial] = []
    good, bad = lo - 1, hi + 1                 # virtual bounds, never measured
    while bad - good > 1:
        q = (good + bad) // 2
        t = measure(q)
        t.q = q
        trials[q] = t
        order.append(t)
        if t.margin(target_mean, target_low) >= 0:
            good = q
        else:
            bad = q
    tt = dict(target_mean=target_mean, target_low=target_low)
    if good >= lo:
        if good < hi:
            return SearchResult(good, True, order, trials[good + 1].limiting(target_mean, target_low), good + 1, **tt)
        return SearchResult(good, True, order, None, None, **tt)
    return SearchResult(lo, False, order, trials[lo].limiting(target_mean, target_low), lo, **tt)


# ---------------------------------------------------------------------- sample segments
def complexity_windows(ffprobe: str, path: Path, stream_index: int, duration: float,
                       window: float, cancel=None) -> List[Tuple[float, int]]:
    """(start second, compressed bytes) of every `window`-second span, from packet sizes only
    (no decoding). More bytes at the same source settings = more detail / motion."""
    r = run(cancel=cancel, cmd=[ffprobe, "-v", "error", "-select_streams", str(stream_index), "-show_entries",
             "packet=pts_time,dts_time,size", "-of", "csv=p=0", str(path)], timeout=600)
    per_sec: Dict[int, int] = {}
    for line in (r.stdout or "").splitlines():
        parts = line.split(",")
        if len(parts) < 3:
            continue
        t = parts[0] if parts[0] not in ("", "N/A") else parts[1]
        try:
            sec, size = int(float(t)), int(parts[2])
        except ValueError:
            continue
        per_sec[sec] = per_sec.get(sec, 0) + size
    w = max(1, int(round(window)))
    last = max(0, int(duration) - w)
    return [(float(s), sum(per_sec.get(s + i, 0) for i in range(w))) for s in range(0, last + 1)]


BLACK_LUMA = 24.0        # 8-bit average luma at or below this counts as a black frame (fades, lens cap)


@dataclass
class Look:
    """What one second looks like, from its key frame(s): average luma (8-bit), detail (mean Sobel edge
    strength) and motion (mean change from the previous key frame)."""
    luma: float
    detail: float
    motion: float


def look_per_second(ffmpeg: str, path: Path, stream_index: int, cancel=None) -> Dict[int, Look]:
    """Look per second, from key frames only, decoded small: cheap even for long files (5 min of 2.7K: ~10 s).
    Packet sizes cannot tell detail apart in constant-bitrate footage; this can. Empty when it cannot
    be measured."""
    import tempfile
    graph = ("scale=192:-2,format=gray,signalstats,metadata=print:file=look_a.txt,"
             "sobel,signalstats,metadata=print:file=look_b.txt")
    with tempfile.TemporaryDirectory(prefix="vidpack_look_") as work:
        r = run(cancel=cancel, timeout=1800, cwd=work, cmd=[
            ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-skip_frame", "nokey", "-noautorotate",
            "-i", str(path), "-map", f"0:{stream_index}", "-vf", graph, "-fps_mode", "passthrough", "-f", "null", "-"])
        if r.returncode != 0:
            return {}
        a, b = (_read_stats(Path(work) / n) for n in ("look_a.txt", "look_b.txt"))
    per: Dict[int, List[Look]] = {}
    for t, st in a.items():
        if t in b:
            per.setdefault(int(t), []).append(Look(st.get("YAVG", 0.0), b[t].get("YAVG", 0.0), st.get("YDIF", 0.0)))
    first = min(a) if a else None
    if first is not None and int(first) in per:          # the first key frame has nothing to differ from
        per[int(first)][0].motion = per[int(first)][-1].motion if len(per[int(first)]) > 1 else 0.0
    return {sec: Look(*(sum(getattr(x, f) for x in v) / len(v) for f in ("luma", "detail", "motion")))
            for sec, v in per.items()}


def _read_stats(path: Path) -> Dict[float, Dict[str, float]]:
    out: Dict[float, Dict[str, float]] = {}
    cur = None
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.search(r"pts_time:([0-9.]+)", line)
        if m:
            cur = out.setdefault(float(m.group(1)), {})
            continue
        m = re.match(r"lavfi\.signalstats\.(\w+)=([-0-9.e]+)", line.strip())
        if m and cur is not None:
            cur[m.group(1)] = float(m.group(2))
    return out


def _window_look(looks: Dict[int, Look], start: float, window: float) -> List[Look]:
    """Per-second looks inside [start, start + window); the nearest key frame when there is none inside."""
    vals = [looks[s] for s in range(int(start), int(math.ceil(start + window))) if s in looks]
    if vals or not looks:
        return vals
    return [looks[min(looks, key=lambda s: abs(s - (start + window / 2)))]]   # long GOP


def _ranks(starts: List[float], vals: List[float]) -> Dict[float, float]:
    """0 (lowest) ... 1 (highest), ties share a rank: robust to outliers and to the scale of the measure."""
    order = sorted(set(vals))
    pos = {v: i / (len(order) - 1) if len(order) > 1 else 0.0 for i, v in enumerate(order)}
    return {s: pos[v] for s, v in zip(starts, vals)}


def darkest_smooth(windows: List[Tuple[float, int]], looks: Dict[int, Look], duration: float, window: float,
                   edge: float) -> Optional[float]:
    """Start of the darkest window with the least detail and motion: lowest rank(luma) + (rank(detail) +
    rank(motion)) / 2, skipping the first and last `edge` seconds and any window with a black second in it
    (fades, lens cap). Without looks: the window with the fewest bytes."""
    cand = [(s, b) for s, b in windows if s >= edge and s + window <= duration - edge]
    lk = {s: _window_look(looks, s, window) for s, _ in cand}
    cand = [(s, b) for s, b in cand if not lk[s] or min(x.luma for x in lk[s]) > BLACK_LUMA]
    if not cand:
        return None
    starts = [s for s, _ in cand]
    if not all(lk[s] for s in starts):
        return min(cand, key=lambda c: (c[1], c[0]))[0]
    avg = {f: [sum(getattr(x, f) for x in lk[s]) / len(lk[s]) for s in starts] for f in ("luma", "detail", "motion")}
    rl, rd, rm = (_ranks(starts, avg[f]) for f in ("luma", "detail", "motion"))
    return min(starts, key=lambda s: (rl[s] + (rd[s] + rm[s]) / 2, s))


def whole_only(duration: float, window: float, edge: float = 2.0) -> bool:
    """Too short for 5 separate windows away from the first and last `edge` seconds."""
    return duration < 5 * window + 2 * edge


def plan_segments(windows: List[Tuple[float, int]], looks: Dict[int, Look], duration: float,
                  window: float, edge: float = 2.0) -> List[Segment]:
    """The 5 sample segments: the busiest, the darkest and smoothest, and 3 evenly spread (the middle of
    each third), never overlapping: a segment that would overlap one already placed moves on by one
    window (backwards from the end when it runs out of room). The busiest and the darkest are placed
    first, so they keep their exact position. A video too short for 5 separate windows away from the
    first and last `edge` seconds gets one segment: the whole video."""
    if whole_only(duration, window, edge):
        return [Segment("整片", 0.0, duration)]
    limit = duration - window
    wanted: List[Tuple[str, Optional[float]]] = []
    inside = [(s, b) for s, b in windows if s + window <= duration + 0.01]
    wanted.append(("最复杂", max(inside, key=lambda w: (w[1], -w[0]))[0] if inside else None))
    wanted.append(("最暗", darkest_smooth(windows, looks, duration, window, edge)))
    for k in range(3):
        wanted.append((f"均匀{k + 1}", (k + 0.5) * duration / 3 - window / 2))
    placed: List[Segment] = []

    def free(s):
        return 0 <= s <= limit + 1e-6 and all(abs(s - p.start) >= window - 1e-6 for p in placed)

    for kind, s in wanted:
        if s is None:
            s = (len(placed) + 0.5) * duration / 5 - window / 2
        s = max(0.0, min(limit, s))
        tries = [s + i * window for i in range(int(duration / window) + 2)]
        tries += [s - i * window for i in range(1, int(duration / window) + 2)]
        tries += [i * window / 4 for i in range(int(limit * 4 / window) + 1)]     # any free spot at all
        pos = next((t for t in tries if free(t)), None)
        if pos is None:
            return [Segment("整片", 0.0, duration)]
        placed.append(Segment(kind, round(pos, 3), window))
    order = {"均匀1": 0, "均匀2": 1, "均匀3": 2, "最复杂": 3, "最暗": 4}
    return sorted(placed, key=lambda g: order[g.kind])
