"""Picture-quality measurement and quality-value search, shared by the engine (automatic CQ)
and tools/tuning/tune.py (research). Standard library only.

VMAF is computed with FFmpeg's libvmaf on the CPU (libvmaf_cuda is used when the FFmpeg
build has it). Frames are paired by frame number, not timestamp, so variable-frame-rate
footage and samples cut with -ss line up as long as both sides are decoded the same way.
"""
from __future__ import annotations

import json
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

    @property
    def mean(self) -> float:
        return sum(self.frames) / len(self.frames) if self.frames else 0.0

    def low(self, pct: float) -> float:
        return percentile(self.frames, pct)


def vmaf(ffmpeg: str, dist: Path, ref: Path, workdir: Path, *, ref_args: Sequence[str] = (),
         dist_args: Sequence[str] = (), model: str = DEFAULT_MODEL, threads: int = 0,
         scale_height: Optional[int] = None, tag: str = "", use_cuda: bool = True, cancel=None) -> VmafResult:
    """Per-frame VMAF of `dist` against `ref`.

    ref_args / dist_args go before each -i (e.g. ["-ss", "12", "-t", "4"] to compare a segment
    of a long source). scale_height: scale both sides down to this height first when they are
    taller (4K -> 1080p: the model is trained at 1080p, and it is ~4x faster).
    """
    threads = threads or os.cpu_count() or 4
    log = f"vmaf_{tag or dist.stem}.json"
    scale = f",scale=-2:'min({scale_height},ih)':flags=bicubic" if scale_height else ""
    inputs = ["-noautorotate", *dist_args, "-i", str(dist), "-noautorotate", *ref_args, "-i", str(ref)]
    graphs = []
    if use_cuda and has_vmaf_cuda(ffmpeg):        # GPU VMAF when the build has it; CPU otherwise
        prep = f"setpts=N/(FRAME_RATE*TB){scale},format=yuv420p,hwupload_cuda"
        graphs.append(f"[0:v]{prep}[d];[1:v]{prep}[r];"
                      f"[d][r]libvmaf_cuda=log_fmt=json:log_path={log}:shortest=1")
    prep = f"setpts=N/(FRAME_RATE*TB){scale},format=yuv420p10le"
    graphs.append(f"[0:v]{prep}[d];[1:v]{prep}[r];"
                  f"[d][r]libvmaf=model=version={model}:log_fmt=json:log_path={log}:n_threads={threads}:shortest=1")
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
    return VmafResult([f["metrics"]["vmaf"] for f in data.get("frames", [])])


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
class Trial:
    q: int
    mean: float
    low: float                 # the chosen percentile (e.g. 5th) of per-frame VMAF
    size: int = 0              # bytes of the encoded samples
    seconds: float = 0.0

    def margin(self, target_mean: float, target_low: float) -> float:
        """>= 0 means the target is met; the smaller of the two distances to it."""
        return min(self.mean - target_mean, self.low - target_low)


@dataclass
class SearchResult:
    q: int                     # quality value to use
    reached: bool              # False: nothing in the range met the target, q = range minimum
    trials: List[Trial] = field(default_factory=list)

    @property
    def best_trial(self) -> Optional[Trial]:
        """The trial that came closest to (or furthest above) the target."""
        return max(self.trials, key=lambda t: (t.mean, t.low)) if self.trials else None


def interp_search(measure: Callable[[int], Trial], lo: int, hi: int, start: int, step: int,
                  target_mean: float, target_low: float, max_trials: int = 4) -> SearchResult:
    """Largest q in [lo, hi] that meets the target, in at most `max_trials` measurements.

    1st trial at `start` (e.g. the average best q of similar footage), 2nd one `step` up or
    down, then linear interpolation of the margin to the target between the closest passing
    and failing trials. Only a q that was actually measured and passed is ever returned;
    if none passed, the range minimum is returned with reached=False.
    """
    lo, hi = min(lo, hi), max(lo, hi)
    step = max(1, step)
    trials: Dict[int, Trial] = {}

    def passed(q):
        return trials[q].margin(target_mean, target_low) >= 0

    def do(q):
        trials[q] = measure(q)
        trials[q].q = q

    do(max(lo, min(hi, start)))
    while len(trials) < max_trials:
        ok = [q for q in trials if passed(q)]
        bad = [q for q in trials if not passed(q)]
        best = max(ok) if ok else None
        fail_above = min((q for q in bad if best is None or q > best), default=None)
        if best is not None and (best == hi or (fail_above is not None and fail_above - best <= 1)):
            break                                        # bracket closed or top of range reached
        if best is None and min(bad) == lo:
            break                                        # even the range minimum fails
        nxt = _next_q(trials, best, fail_above, lo, hi, step, target_mean, target_low)
        if nxt is None or nxt in trials:
            break
        do(nxt)
    ok = [q for q in trials if passed(q)]
    order = list(trials.values())                       # in the order they were measured
    if ok:
        return SearchResult(max(ok), True, order)
    return SearchResult(lo, False, order)


def _next_q(trials: Dict[int, Trial], best: Optional[int], fail_above: Optional[int], lo: int, hi: int,
            step: int, tm: float, tl: float) -> Optional[int]:
    if best is not None and fail_above is not None:
        a, b = trials[best], trials[fail_above]          # bracket: interpolate inside it
        q = _cross(a, b, tm, tl)
        q = int(q) if q is not None else (best + fail_above) // 2
        q = max(best + 1, min(fail_above - 1, q))
        return q
    if best is not None:                                 # all passing so far: go up
        if len(trials) == 1:
            return min(hi, best + step)
        q = _cross_from_two(trials, tm, tl)
        q = int(q) if q is not None else best + step
        return max(best + 1, min(hi, q, best + 2 * step))
    lowest_fail = min(trials)                            # all failing so far: go down
    if len(trials) == 1:
        return max(lo, lowest_fail - step)
    q = _cross_from_two(trials, tm, tl)
    q = int(q) if q is not None else lowest_fail - step
    return min(lowest_fail - 1, max(lo, q, lowest_fail - 2 * step))


def _cross(a: Trial, b: Trial, tm: float, tl: float) -> Optional[float]:
    """q where the margin line through a and b crosses zero."""
    ma, mb = a.margin(tm, tl), b.margin(tm, tl)
    if a.q == b.q or ma == mb:
        return None
    return a.q + (b.q - a.q) * ma / (ma - mb)


def _cross_from_two(trials: Dict[int, Trial], tm: float, tl: float) -> Optional[float]:
    last = sorted(trials.values(), key=lambda t: t.q)
    a, b = (last[-2], last[-1]) if last[-1].margin(tm, tl) >= 0 else (last[0], last[1])
    return _cross(a, b, tm, tl)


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


def pick_segments(windows: List[Tuple[float, int]], duration: float, count: int, window: float) -> List[float]:
    """Start times of `count` sample windows: the duration is cut into `count` equal strata and
    the busiest window of each is taken, so the samples spread over the whole video and the
    busiest scene of all is always among them."""
    if not windows:
        step = max(0.0, duration - window) / max(1, count)
        return [round(i * step, 3) for i in range(count)]
    starts: List[float] = []
    span = max(window, duration) / count
    for i in range(count):
        a, b = i * span, (i + 1) * span
        inside = [w for w in windows if a <= w[0] < b and w[0] + window <= duration + 0.01]
        if inside:
            starts.append(max(inside, key=lambda w: w[1])[0])
    return sorted(set(starts))


def segment_count(duration: float) -> int:
    """3 samples up to 5 min, 4 up to 15 min, 5 beyond."""
    return 3 if duration <= 300 else 4 if duration <= 900 else 5
