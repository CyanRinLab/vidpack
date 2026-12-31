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
    """libvmaf_cuda: VMAF computed on the graphics card (few FFmpeg builds have it)."""
    return _gpu(ffmpeg)[0]


def has_nvdec(ffmpeg: str) -> bool:
    """CUDA decoding (NVDEC): decode on the graphics card, scale and VMAF on the CPU."""
    return _gpu(ffmpeg)[1]


def _gpu(ffmpeg: str) -> Tuple[bool, bool]:
    if ffmpeg not in _cuda_cache:
        filters = run([ffmpeg, "-hide_banner", "-filters"]).stdout or ""
        accels = run([ffmpeg, "-hide_banner", "-hwaccels"]).stdout or ""
        has = lambda name: bool(re.search(rf"^\s*\S+\s+{name}\s", filters, re.M))
        cuda = bool(re.search(r"^\s*cuda\s*$", accels, re.M))
        _cuda_cache[ffmpeg] = (cuda and has("libvmaf_cuda") and has("scale_cuda"), cuda)
    return _cuda_cache[ffmpeg]


def vmaf_mode(ffmpeg: str) -> str:
    """How VMAF will be computed, as text for the log."""
    if has_vmaf_cuda(ffmpeg):
        return "显卡解码 + 显卡 VMAF（libvmaf_cuda）"
    if has_nvdec(ffmpeg):
        return "显卡解码（NVDEC），CPU 缩放和算 VMAF（这个 FFmpeg 没有 libvmaf_cuda）"
    return "CPU 解码和 VMAF（这个 FFmpeg 没有 CUDA 解码）"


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
    use_cuda: decode on the graphics card when the build can (NVDEC), and compute VMAF there too when it
    has libvmaf_cuda. Decoding is most of the time: 60 s of 2.7K HEVC takes 59 s with CPU decoding and
    19 s with NVDEC. With NVDEC the frames come back to the CPU and are scaled by the same bicubic
    swscale as without it, so the scores are identical (scale_cuda ignores full/limited range and
    scored full-range footage ~0.5 lower). Falls back to the CPU when a GPU path fails (e.g. a format
    NVDEC cannot decode).
    subsample: score only every n-th frame (libvmaf n_subsample).
    """
    threads = threads or os.cpu_count() or 4
    log = f"vmaf_{tag or dist.stem}.json"
    sub = f":n_subsample={int(subsample)}" if subsample and subsample > 1 else ""
    hs = f"'min({scale_height},ih)'" if scale_height else "ih"
    cpu_lib = f"libvmaf=model=version={model}:log_fmt=json:log_path={log}:n_threads={threads}:shortest=1{sub}"
    attempts = []          # (input args per side, filter graph)
    if use_cuda and has_vmaf_cuda(ffmpeg):
        prep = f"setpts=N/(FRAME_RATE*TB),scale_cuda=-2:{hs}:format=yuv420p"
        attempts.append((["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"],
                         f"[0:v]{prep}[d];[1:v]{prep}[r];[d][r]libvmaf_cuda=log_fmt=json:log_path={log}:shortest=1{sub}"))
    scale = f",scale=-2:'min({scale_height},ih)':flags=bicubic" if scale_height else ""
    prep = f"setpts=N/(FRAME_RATE*TB){scale},format=yuv420p10le"
    cpu_graph = f"[0:v]{prep}[d];[1:v]{prep}[r];[d][r]{cpu_lib}"
    if use_cuda and has_nvdec(ffmpeg):
        attempts.append((["-hwaccel", "cuda"], cpu_graph))
    attempts.append(([], cpu_graph))
    r = None
    for dec, graph in attempts:
        inputs = [*dec, "-noautorotate", *dist_args, "-i", str(dist), *dec, "-noautorotate", *ref_args, "-i", str(ref)]
        cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", *inputs, "-lavfi", graph, "-f", "null", "-"]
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
    spots: List["LowSpot"] = field(default_factory=list)   # 1 s windows with too many low frames (校验点 and 整片 only)
    size: int = 0              # bytes of this encoded sample

    def margin(self, target_mean: float, target_low: float) -> float:
        """The 校验点 (whole-file check spot) is cut on purpose around the worst second, so its percentile
        is not judged: only its mean here, and its low-frame spots (see passes)."""
        if self.kind == "校验点":
            return self.mean - target_mean
        return min(self.mean - target_mean, self.low - target_low)

    def passes(self, target_mean: float, target_low: float) -> bool:
        return self.margin(target_mean, target_low) >= 0 and not self.spots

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

    def passes(self, target_mean: float, target_low: float) -> bool:
        """Every segment meets its standard (校验点 and 整片 also have no 1 s window with too many low frames)."""
        if self.segments:
            return all(s.passes(target_mean, target_low) for s in self.segments)
        return self.margin(target_mean, target_low) >= 0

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
    exact: bool = True         # False: the trials ran out before the next q up was measured

    @property
    def best_trial(self) -> Optional[Trial]:
        """reached: the chosen trial. Otherwise the trial that came closest to the target."""
        if not self.trials:
            return None
        if self.reached:
            return next(t for t in self.trials if t.q == self.q)
        return max(self.trials, key=lambda t: t.margin(self.target_mean, self.target_low))


SLOPE = 0.4              # typical loss of margin (VMAF points) per q step; only used to guess where to try next
SURE = 0.5               # margin per step above which a q is tried although failing would use up the trials


def max_trials(lo: int, hi: int) -> int:
    """As many trials as halving needs to find the answer in lo..hi (which may be "none passes")."""
    return math.ceil(math.log2(abs(hi - lo) + 2))


def start_q(lo: int, hi: int, window: Optional[Tuple[int, int]] = None) -> int:
    """The first q to try: the middle of the range, or of `window` as far as the rest can still be
    settled within max_trials whatever comes out."""
    reach = 2 ** (max_trials(lo, hi) - 1)
    q = sum(window) // 2 if window else (lo + hi) // 2
    return max(lo, hi + 1 - reach, min(hi, lo - 1 + reach, q))


def _next_q(trials: Dict[int, Trial], good: int, bad: int, target_mean: float, target_low: float, left: int) -> int:
    """The q to try next, strictly between good (passes) and bad (fails): the highest one expected to
    pass, from how far the measured neighbours are from the target. Halving when that says nothing.
    left: trials that may still be made, this one included. The guess is held to where the remaining ones
    are sure to settle the rest, except far above the target (then it is worth going up at once)."""
    middle = (good + bad) // 2
    above = trials[good].margin(target_mean, target_low) if good in trials else None
    below = trials[bad].margin(target_mean, target_low) if bad in trials else None
    if below is not None and below >= 0:       # failed for its low-frame spots: the margin says nothing
        return middle
    if above is not None and below is not None:
        guess = good + (bad - good) * above / (above - below)
    elif above is not None:
        guess = good + above / SLOPE
    else:
        guess = bad + below / SLOPE
    q = max(good + 1, min(bad - 1, math.floor(guess + 1e-9)))
    reach = 2 ** (left - 1)
    lowest, highest = bad - reach, good + reach
    if lowest > highest:                       # an upward jump failed: not all can be settled any more,
        return q                               # but now there is a measurement on both sides to go by
    if q > highest and above is not None and above >= SURE * (q - good):
        return q
    return max(lowest, min(highest, q))


def bisect_search(measure: Callable[[int], Trial], lo: int, hi: int,
                  target_mean: float, target_low: float, window: Optional[Tuple[int, int]] = None) -> SearchResult:
    """Largest q in [lo, hi] whose trial meets the target in every segment.

    Narrows down between the highest q known to pass and the lowest q known to fail, until both
    neighbours are measured: q passed and q+1 failed (or q is the top of the range, or the bottom of
    the range failed). The first q is the middle of the range; the next ones are picked from how far
    the last results are from the target (_next_q). A guess only decides what is tried next: the
    answer always rests on real encodes + VMAF. Assumes quality falls as q rises.

    Never more than max_trials(lo, hi): 4 for 24-36, 5 for 20-42. When a jump far up fails against all
    expectation they can run out; then the answer is the highest q that passed (exact = False).

    window: start in the middle of this span instead (the history median +-2, see start_q).
    """
    lo, hi = min(lo, hi), max(lo, hi)
    trials: Dict[int, Trial] = {}
    order: List[Trial] = []
    good, bad = lo - 1, hi + 1                 # range bounds, never measured
    most = max_trials(lo, hi)
    while bad - good > 1 and len(order) < most:
        q = _next_q(trials, good, bad, target_mean, target_low, most - len(order)) if trials else start_q(lo, hi, window)
        t = measure(q)
        t.q = q
        trials[q] = t
        order.append(t)
        if t.passes(target_mean, target_low):
            good = q
        else:
            bad = q
    tt = dict(target_mean=target_mean, target_low=target_low, exact=bad - good <= 1)
    if good >= lo:
        if bad in trials:
            return SearchResult(good, True, order, trials[bad].limiting(target_mean, target_low), bad, **tt)
        return SearchResult(good, True, order, None, None, **tt)
    return SearchResult(lo, False, order, trials[lo].limiting(target_mean, target_low), lo, **tt)


def history_window(qs: Sequence[int], lo: int, hi: int, min_count: int = 5, max_spread: int = 4,
                   half: int = 2) -> Optional[Tuple[int, int]]:
    """Median +-half of earlier chosen q values for this kind of footage, when there are at least
    min_count of them and they span at most max_spread steps; else None. The search starts in its middle."""
    qs = sorted(int(q) for q in qs)
    if len(qs) < min_count or qs[-1] - qs[0] > max_spread:
        return None
    n = len(qs)
    med = qs[n // 2] if n % 2 else (qs[n // 2 - 1] + qs[n // 2]) / 2
    a, b = int(math.floor(med - half)), int(math.ceil(med + half))
    a, b = max(lo, a), min(hi, b)
    return (a, b) if a <= b else None


# ---------------------------------------------------------------------- whole-file check
@dataclass
class LowSpot:
    """A stretch where 1-second windows hold too many low frames: the union of those windows."""
    start: float               # source seconds
    end: float
    share: float               # the highest share of low frames in one window
    peak: float                # start of that window
    low_frames: int            # low frames in that window
    frames: int                # frames in that window


def low_frame_spots(frames: Sequence[float], fps: float, below: float, share: float, window: float = 1.0,
                    offset: float = 0.0) -> List[LowSpot]:
    """Every window of `window` seconds (starting at each frame) in which the share of frames scoring
    below `below` is >= `share`, merged into stretches. Frame i is at offset + i / fps, so the window
    length is in seconds whatever the frame rate. A window must fit inside the frames; one or two
    bad frames in a second do not count (1 of 60 is 1.7 %)."""
    n = len(frames)
    if n == 0 or fps <= 0:
        return []
    low = [0] * (n + 1)
    for i, v in enumerate(frames):
        low[i + 1] = low[i] + (1 if v < below else 0)
    span = window * fps                       # frames per window (may be fractional)
    out: List[LowSpot] = []
    j = 0
    for i in range(n):
        if i + span > n + 1e-6:               # the window runs past the last frame
            break
        while j < n and j < i + span - 1e-6:
            j += 1
        cnt, tot = low[j] - low[i], j - i
        sh = cnt / tot
        if sh >= share - 1e-9:
            t = offset + i / fps
            if out and t <= out[-1].end + 1e-9:
                g = out[-1]
                g.end = t + window
                if sh > g.share:
                    g.share, g.peak, g.low_frames, g.frames = sh, t, cnt, tot
            else:
                out.append(LowSpot(t, t + window, sh, t, cnt, tot))
    return out


@dataclass
class StepDown:
    q: int                     # quality value to use
    passed: bool               # False: still not good enough at the lowest step allowed
    trials: List[Trial] = field(default_factory=list)
    steps: int = 0             # how far below the starting q


def step_down(measure: Callable[[int], Trial], ok: Callable[[Trial], bool], q: int, lo: int,
              max_steps: int = 2) -> StepDown:
    """From q - 1 down, one step at a time (never below lo, at most max_steps): the first q whose trial
    is ok. None ok: the lowest q tried, passed=False. q already at lo: nothing to try (q, False)."""
    trials: List[Trial] = []
    last = q
    for k in range(1, max_steps + 1):
        cand = q - k
        if cand < lo:
            break
        t = measure(cand)
        t.q = cand
        trials.append(t)
        last = cand
        if ok(t):
            return StepDown(cand, True, trials, k)
    return StepDown(last, False, trials, q - last)


def spot_segment(spot: LowSpot, duration: float, window: float, length: float = 4.0) -> float:
    """Start of a `length`-second segment centred on the spot's worst window, kept inside the video."""
    centre = spot.peak + window / 2
    return round(max(0.0, min(max(0.0, duration - length), centre - length / 2)), 3)


# ---------------------------------------------------------------------- sample segments
def complexity_windows(ffprobe: str, path: Path, stream_index: int, duration: float,
                       window: float, cancel=None) -> List[Tuple[float, int]]:
    """(start second, compressed bytes) of every `window`-second span, from packet sizes only
    (no decoding). More bytes at the same source settings = more detail / motion."""
    r = run(cancel=cancel, cmd=[ffprobe, "-v", "error", "-select_streams", str(stream_index), "-show_entries",
             "packet=pts_time,dts_time,size:format=start_time", "-of", "csv=p=0", str(path)], timeout=600)
    lines = [line.split(",") for line in (r.stdout or "").splitlines()]
    start = 0.0                # -ss counts from the container start (camera .MTS files do not start at 0)
    for parts in lines:
        if len(parts) == 1:
            try:
                start = float(parts[0])
            except ValueError:
                pass
    per_sec: Dict[int, int] = {}
    for parts in lines:
        if len(parts) < 3:
            continue
        t = parts[0] if parts[0] not in ("", "N/A") else parts[1]
        try:
            sec, size = int(float(t) - start), int(parts[2])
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


LUMA_WEIGHT = 3.0        # darkness counts 3x as much as smoothness (detail + motion) when picking 最暗


def darkest_smooth(windows: List[Tuple[float, int]], looks: Dict[int, Look], duration: float, window: float,
                   edge: float, taken: Sequence[float] = ()) -> Optional[float]:
    """Start of the darkest window with little detail and motion:
    lowest LUMA_WEIGHT * luma (0 = darkest window, 1 = brightest) + (rank(detail) + rank(motion)) / 2.
    Luma is scaled by how much darker it really is, so a clearly darker window wins over a slightly
    smoother one. Skips the first and last `edge` seconds, any window with a black second in it (fades,
    lens cap) and windows overlapping `taken` (already placed segments), so the pick is never shifted
    away from what was measured. Without looks: the window with the fewest bytes."""
    cand = [(s, b) for s, b in windows if s >= edge and s + window <= duration - edge
            and all(abs(s - t) >= window for t in taken)]
    lk = {s: _window_look(looks, s, window) for s, _ in cand}
    cand = [(s, b) for s, b in cand if not lk[s] or min(x.luma for x in lk[s]) > BLACK_LUMA]
    if not cand:
        return None
    starts = [s for s, _ in cand]
    if not all(lk[s] for s in starts):
        return min(cand, key=lambda c: (c[1], c[0]))[0]
    sc = darkness_scores(starts, lk)
    return min(starts, key=lambda s: (sc[s]["score"], s))


def darkness_scores(starts: List[float], lk: Dict[float, List[Look]]) -> Dict[float, Dict[str, float]]:
    """Per window: average luma / detail / motion, their 0..1 values used for the score, and the score."""
    avg = {f: [sum(getattr(x, f) for x in lk[s]) / len(lk[s]) for s in starts] for f in ("luma", "detail", "motion")}
    lo_, hi_ = min(avg["luma"]), max(avg["luma"])
    nl = {s: (v - lo_) / (hi_ - lo_) if hi_ > lo_ else 0.0 for s, v in zip(starts, avg["luma"])}
    rd, rm = _ranks(starts, avg["detail"]), _ranks(starts, avg["motion"])
    out = {}
    for i, s in enumerate(starts):
        out[s] = dict(luma=avg["luma"][i], detail=avg["detail"][i], motion=avg["motion"][i],
                      luma_n=nl[s], detail_r=rd[s], motion_r=rm[s],
                      score=LUMA_WEIGHT * nl[s] + (rd[s] + rm[s]) / 2)
    return out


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
    busiest = max(inside, key=lambda w: (w[1], -w[0]))[0] if inside else None
    wanted.append(("最复杂", busiest))
    wanted.append(("最暗", darkest_smooth(windows, looks, duration, window, edge,
                                         [busiest] if busiest is not None else [])))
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
