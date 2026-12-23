"""Side-by-side comparison screenshots: original (left) and encoded (right). Standard library only.

Frames are picked by their real timestamp: both inputs keep their timestamps (-copyts), seek to a
few seconds before the wanted time and take the first frame at or after it (select=gte(t,T)).
Plain -ss seeking can land the two sides on different frames. The PSNR of the two crops then
confirms they show the same frame (well-encoded footage: 35-50 dB; a different frame: far lower).

Per timestamp: <name>_<time>_full.png (each side scaled to 1920 wide) and <name>_<time>_crop.png
(a 1280x720 pixel-for-pixel crop from the middle).

    py -3 -m vidpack.compare ORIGINAL ENCODED --at 2:46.1 [--at 44] [--out DIR]
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence

from .tools import run

ALIGNED_DB = 30.0          # crop PSNR below this: the two sides are probably not the same frame
CROP_W, CROP_H = 1280, 720


@dataclass
class Shot:
    t: float
    full: Optional[Path]
    crop: Optional[Path]
    psnr: Optional[float]   # dB between the two crops; None when it could not be measured
    error: str = ""

    @property
    def aligned(self) -> bool:
        return self.psnr is not None and self.psnr >= ALIGNED_DB

    def describe(self) -> str:
        if self.error:
            return f"{time_label(self.t)}：截图失败：{self.error}"
        p = "∞" if self.psnr == float("inf") else f"{self.psnr:.1f}" if self.psnr is not None else "?"
        note = "" if self.aligned else "（两边可能不是同一帧）"
        return f"{time_label(self.t)}：裁切 PSNR {p} dB{note}"


def time_label(t: float) -> str:
    m, s = divmod(max(0.0, t), 60)
    return f"{int(m)}:{s:06.3f}"


def _file_label(t: float) -> str:
    m, s = divmod(max(0.0, t), 60)
    return f"{int(m):02d}m{s:06.3f}s".replace(".", "_")


def parse_time(text: str) -> float:
    """"166.1", "2:46.1" or "0:02:46.1" -> seconds."""
    parts = [float(p) for p in str(text).strip().split(":")]
    t = 0.0
    for p in parts:
        t = t * 60 + p
    return t


def _font() -> Optional[str]:
    for f in (Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "arial.ttf",
              Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"), Path("/System/Library/Fonts/Helvetica.ttc")):
        if f.exists():
            return f.as_posix().replace(":", "\\:")
    return None


def _label(text: str) -> str:
    font = _font()
    if not font:
        return ""
    return (f",drawtext=fontfile='{font}':text='{text}':x=20:y=20:fontsize=36:fontcolor=white"
            f":box=1:boxcolor=black@0.6:boxborderw=10")


def shots(ffmpeg: str, original: Path, encoded: Path, times: Sequence[float], out_dir: Path,
          name: Optional[str] = None, cancel=None) -> List[Shot]:
    """Full-frame and crop pairs at each time (seconds into the original). Returns one Shot per time."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    name = name or Path(encoded).stem
    result: List[Shot] = []
    for t in times:
        t = round(max(0.0, float(t)), 3)
        pre = max(0.0, t - 3)
        # -start_at_zero: t counts from each file's own start (camera .MTS files do not start at 0)
        inputs = ["-copyts", "-start_at_zero", "-ss", f"{pre:.3f}", "-i", str(original),
                  "-ss", f"{pre:.3f}", "-i", str(encoded)]
        sel = f"select='gte(t\\,{t})'"
        crop = f"crop='min({CROP_W},iw)':'min({CROP_H},ih)':(iw-ow)/2:(ih-oh)/2"
        tl = time_label(t).replace(":", "m") + "s"
        paths = {}
        error = ""
        for kind, prep in (("full", "scale=1920:-2:flags=lanczos"), ("crop", crop)):
            dst = out_dir / f"{name}_{_file_label(t)}_{kind}.png"
            graph = (f"[0:v]{sel},{prep},format=rgb24{_label('ORIGINAL  ' + tl)}[a];"
                     f"[1:v]{sel},{prep},format=rgb24{_label('ENCODED  ' + tl)}[b];"
                     f"[a][b]hstack=inputs=2,format=rgb24")
            r = run([ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y", *inputs, "-filter_complex", graph,
                     "-frames:v", "1", "-fps_mode", "passthrough", str(dst)], cancel=cancel)
            if r.returncode == 0 and dst.exists():
                paths[kind] = dst
            else:
                error = (r.stderr or "").strip().splitlines()[-1:] or [f"exit {r.returncode}"]
                error = error[0][:200]
        psnr = None
        if "crop" in paths:
            graph = (f"[0:v]{sel},{crop},format=yuv444p[a];[1:v]{sel},{crop},format=yuv444p[b];[a][b]psnr")
            r = run([ffmpeg, "-hide_banner", "-nostdin", "-v", "info", *inputs, "-filter_complex", graph,
                     "-frames:v", "1", "-f", "null", "-"], cancel=cancel)
            m = re.search(r"average:(inf|[0-9.]+)", r.stderr or "")
            if m:
                psnr = float("inf") if m.group(1) == "inf" else float(m.group(1))
        result.append(Shot(t, paths.get("full"), paths.get("crop"), psnr, error))
    return result
