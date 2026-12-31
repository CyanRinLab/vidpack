"""Read everything we need about a source file: ffprobe streams + (optionally) ExifTool tags."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .exiftool import ExifTool
from .tools import run


class ProbeError(Exception):
    pass


def parse_rate(text) -> Optional[float]:
    """'30000/1001' -> 29.97; None if unusable."""
    try:
        n, d = (float(x) for x in str(text).split("/"))
        return n / d if n > 0 and d > 0 else None
    except ValueError:
        return None


def to_float(text, default: float = 0.0) -> float:
    try:
        return float(text)
    except (TypeError, ValueError):
        return default


def ffprobe_json(ffprobe: str, path: Path, extra: List[str] = None) -> Dict[str, Any]:
    cmd = [ffprobe, "-v", "error", *(extra or ["-show_format", "-show_streams"]), "-of", "json", str(path)]
    r = run(cmd)
    if r.returncode != 0:
        raise ProbeError(r.stderr.strip() or "ffprobe failed")
    try:
        return json.loads(r.stdout or "{}")
    except json.JSONDecodeError as e:
        raise ProbeError(f"ffprobe output unreadable: {e}")


def _side_data(items: List[dict], kind: str) -> Optional[dict]:
    for d in items or []:
        if kind.lower() in d.get("side_data_type", "").lower():
            return d
    return None


@dataclass
class MediaInfo:
    path: Path
    size: int
    mtime: float
    mtime_ns: int
    ctime: float
    duration: float
    format_tags: Dict[str, str]
    video: Dict[str, Any]
    audio: List[Dict[str, Any]]
    exif: Dict[str, Any] = field(default_factory=dict)
    frame_side_data: List[dict] = field(default_factory=list)
    bit_rate: int = 0                    # container bit rate, bits/s
    start: float = 0.0                   # container start time: the earliest stream
    streams: List[Dict[str, Any]] = field(default_factory=list)   # every stream of the file

    # ---- tag lookup ----
    def ff_tag(self, *names: str) -> str:
        """First non-empty container tag among names (case-insensitive)."""
        low = {k.lower(): v for k, v in self.format_tags.items()}
        for n in names:
            v = low.get(n.lower())
            if v not in (None, ""):
                return str(v)
        return ""

    def exif_tag(self, *names: str) -> Any:
        """First non-empty ExifTool value. 'Group:Name' exact, or bare 'Name' in any group."""
        for n in names:
            if ":" in n:
                v = self.exif.get(n)
                if v not in (None, ""):
                    return v
            else:
                for k, v in self.exif.items():
                    if k.split(":", 1)[-1] == n and v not in (None, ""):
                        return v
        return None

    # ---- video properties ----
    @property
    def fps(self) -> float:
        return parse_rate(self.video.get("avg_frame_rate")) or parse_rate(self.video.get("r_frame_rate")) or 30.0

    @property
    def video_delay(self) -> float:
        """Seconds the video starts after the earliest stream (audio that begins first)."""
        return max(0.0, to_float(self.video.get("start_time")) - self.start)

    @property
    def is_vfr(self) -> bool:
        r, a = parse_rate(self.video.get("r_frame_rate")), parse_rate(self.video.get("avg_frame_rate"))
        return bool(r and a and abs(r - a) / r > 0.01)

    @property
    def pix_fmt(self) -> str:
        return self.video.get("pix_fmt", "") or ""

    @property
    def chroma(self) -> str:
        p = self.pix_fmt
        for c in ("444", "422", "420", "411", "440"):
            if c in p:
                return c
        return "420" if p.startswith(("nv12", "p010", "p016")) else "?"

    @property
    def bit_depth(self) -> int:
        raw = self.video.get("bits_per_raw_sample")
        if raw and str(raw).isdigit():
            return int(raw)
        p = self.pix_fmt
        for b in (16, 14, 12, 10):
            if f"p{b}" in p or p.startswith(f"p0{b}") or f"{b}le" in p or f"{b}be" in p:
                return b
        return 8

    def color(self, key: str) -> str:
        v = self.video.get(key) or ""
        return "" if v in ("unknown", "unspecified", "reserved") else v

    @property
    def transfer(self) -> str:
        return self.color("color_transfer")

    @property
    def rotation(self) -> float:
        d = _side_data(self.video.get("side_data_list"), "Display Matrix")
        return to_float(d.get("rotation")) if d else 0.0

    @property
    def display_size(self) -> "tuple[int, int]":
        """(width, height) as a player shows it: non-square pixels stretched, rotation applied."""
        w, h = int(self.video.get("width") or 0), int(self.video.get("height") or 0)
        try:
            n, d = (int(x) for x in str(self.video.get("sample_aspect_ratio") or "1:1").split(":"))
            w = round(w * n / d) if n > 0 and d > 0 else w
        except ValueError:
            pass
        return (h, w) if round(self.rotation / 90) % 2 else (w, h)

    @property
    def dovi(self) -> Optional[dict]:
        return _side_data(self.video.get("side_data_list"), "DOVI configuration")

    @property
    def mastering(self) -> Optional[dict]:
        return (_side_data(self.video.get("side_data_list"), "Mastering display")
                or _side_data(self.frame_side_data, "Mastering display"))

    @property
    def content_light(self) -> Optional[dict]:
        return (_side_data(self.video.get("side_data_list"), "Content light level")
                or _side_data(self.frame_side_data, "Content light level"))


def first_video_stream(streams: List[dict]) -> Optional[dict]:
    """First real video stream (not a cover picture / thumbnail)."""
    for s in streams:
        if s.get("codec_type") != "video":
            continue
        if s.get("disposition", {}).get("attached_pic"):
            continue
        if s.get("codec_name") in ("mjpeg", "png", "bmp") and not parse_rate(s.get("avg_frame_rate")):
            continue
        return s
    return None


def probe_file(path: Path, ffprobe: str, exiftool: Optional[ExifTool] = None) -> MediaInfo:
    data = ffprobe_json(ffprobe, path)
    streams = data.get("streams", [])
    v = first_video_stream(streams)
    if v is None:
        raise ProbeError("没有视频流")
    st = path.stat()
    info = MediaInfo(
        path=path,
        size=st.st_size,
        mtime=st.st_mtime,
        mtime_ns=st.st_mtime_ns,
        ctime=getattr(st, "st_birthtime", st.st_ctime),
        duration=to_float(data.get("format", {}).get("duration")) or to_float(v.get("duration")),
        format_tags=data.get("format", {}).get("tags", {}) or {},
        video=v,
        audio=[s for s in streams if s.get("codec_type") == "audio"],
        bit_rate=int(to_float(data.get("format", {}).get("bit_rate"))),
        start=to_float(data.get("format", {}).get("start_time")),
        streams=streams,
    )
    # HDR10 mastering data may live only in the bitstream (SEI) -> read the first frame.
    if info.transfer in ("smpte2084", "arib-std-b67") and not (info.mastering and info.content_light):
        try:
            fr = ffprobe_json(ffprobe, path, ["-select_streams", f"{v['index']}", "-read_intervals", "%+#1",
                                              "-show_frames", "-show_entries", "frame=side_data_list"])
            frames = fr.get("frames", [])
            info.frame_side_data = frames[0].get("side_data_list", []) if frames else []
        except ProbeError:
            pass
    if exiftool and exiftool.available:
        info.exif = exiftool.read(path)
    return info
