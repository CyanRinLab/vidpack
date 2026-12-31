"""Is a file whole? Decodes originals before, and finished files after, a compression. Standard library only.

decode()          decodes the video and every audio track completely, with the time of every frame
check_source()    an original against its own header: errors, missing frames, missing time -> damaged
stream_plan()     what happens to every stream that is not the video or audio: dropped, kept, or not possible
header_problems() a finished file against its original: size, rotation, bit depth, colour, HDR, streams
check_output()    a finished file decoded completely and compared with the decoded original

HEVC is decoded on the graphics card (about 12x faster); when that finds anything, the CPU decodes again and
its answer counts. Everything else is decoded on the CPU: for H.264 and AV1 the card hides damaged data
(one flipped bit in an AV1 file: the CPU noticed 11 of 12, the card 0 of 12).
"""
from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .core.probe import MediaInfo, ProbeError, ffprobe_json, first_video_stream, to_float
from .core.quality import has_nvdec
from .core.tools import run

TIME_TOLERANCE = 0.1          # seconds, or one frame when that is longer
VFR_FRAMES = 1                # frames a variable-frame-rate file may differ by; others must match exactly
OUTPUT_BITS = 10
GPMD = "gpmd"                       # data track of GoPro cameras: gyroscope, accelerometer, GPS
GYRO_KEPT = "GoPro 数据轨（gpmd）已保留：陀螺仪、GPS"
GYRO_GONE = "成品里没有陀螺仪和 GPS 数据，不能再用它做后期防抖；需要时请留着原片"
COVER = "attached_pic"        # name of cover pictures in settings.json streams.drop
COVER_LABEL = "封面图"
TEXT_SUBTITLES = {"mov_text", "subrip", "srt", "ass", "ssa", "webvtt", "text"}


@dataclass
class Track:
    frames: int = 0
    start: float = 0.0
    end: float = 0.0          # end of the last frame

    @property
    def length(self) -> float:
        return self.end - self.start


@dataclass
class Decoded:
    video: Track
    audio: List[Track]
    errors: List[str] = field(default_factory=list)
    seconds: float = 0.0


# ---------------------------------------------------------------------- decoding
def _errors(stderr: str) -> List[str]:
    """FFmpeg's error lines without their "[h264 @ 0x...]" prefix. Left out: remarks of the null output about
    the order of time stamps, which say nothing about the data."""
    out = []
    for line in (stderr or "").splitlines():
        if line.strip() and not line.startswith("[null @"):
            out.append(re.sub(r"^(\[[^\]]*\]\s*)+", "", line).strip())
    return out


def _track(path: Path, length_of_last) -> Track:
    rows = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            t, samples = line.split()
            rows.append((float(t), int(samples)))
        except ValueError:            # a frame without a time stamp still counts as a frame
            rows.append((None, 0))
    timed = [r for r in rows if r[0] is not None]
    if not timed:
        return Track(len(rows))
    last = max(timed)
    return Track(len(rows), min(timed)[0], last[0] + length_of_last(last[1]))


def decode(ffmpeg: str, path: Path, info: MediaInfo, audio: Sequence[Dict[str, Any]], gpu: bool,
           cancel=None) -> Decoded:
    """Decode the video and these audio streams from beginning to end."""
    t0 = monotonic()
    hw = ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"] if gpu else []
    with tempfile.TemporaryDirectory(prefix="vidpack_verify_") as work:
        stats = [Path(work) / f"{i}.txt" for i in range(1 + len(audio))]     # one file each: streams run in parallel
        cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error", *hw, "-noautorotate", "-i", str(path),
               "-map", f"0:{info.video['index']}"]
        for s in audio:
            cmd += ["-map", f"0:{s['index']}"]
        cmd += ["-fps_mode", "passthrough"]
        for i, f in enumerate(stats):
            spec = "v:0" if i == 0 else f"a:{i - 1}"
            cmd += [f"-stats_enc_pre:{spec}", str(f), f"-stats_enc_pre_fmt:{spec}", "{t} {samp}" if i else "{t} 0"]
        r = run([*cmd, "-f", "null", "-"], cancel=cancel)
        errors = _errors(r.stderr)
        if r.returncode != 0 and not errors:
            errors = [f"exit code {r.returncode}"]
        video = _track(stats[0], lambda _: 1 / info.fps)
        tracks = [_track(f, lambda n, s=s: n / (to_float(s.get("sample_rate")) or 48000.0))
                  for f, s in zip(stats[1:], audio)]
    return Decoded(video, tracks, errors, monotonic() - t0)


def _decoders(ffmpeg: str, info: MediaInfo) -> List[bool]:
    return [True, False] if info.video.get("codec_name") == "hevc" and has_nvdec(ffmpeg) else [False]


def _error_text(errors: List[str]) -> str:
    return f"解码出错 {len(errors)} 处：{errors[0][:160]}"


def tolerance(info: MediaInfo) -> float:
    return max(TIME_TOLERANCE, 1 / info.fps) + 0.001        # 1 ms: time stamps are rounded


# ---------------------------------------------------------------------- the original
def _stream_seconds(s: Dict[str, Any]) -> float:
    """Length of a stream as its header says (MP4 / MOV: duration, MKV: a DURATION tag), 0 when it does not."""
    if to_float(s.get("duration")):
        return to_float(s["duration"])
    for k, v in (s.get("tags") or {}).items():
        m = re.match(r"(\d+):(\d+):(\d+(?:\.\d+)?)$", str(v)) if k.upper().startswith("DURATION") else None
        if m:
            return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
    return 0.0


def _packets(ffprobe: str, path: Path, index: int, extra: Sequence[str] = ()) -> int:
    """Video packets that are meant to be shown."""
    data = ffprobe_json(ffprobe, path, [*extra, "-select_streams", str(index), "-show_entries", "packet=flags"])
    return sum(1 for p in data.get("packets", []) if "D" not in p.get("flags", ""))


def _trimmed(ffprobe: str, info: MediaInfo, frames: int, header: int) -> bool:
    """Fewer frames than the header counts, because the file was trimmed without re-encoding: the hidden
    frames are still all there, and every frame that should be shown was decoded."""
    i = info.video["index"]
    try:
        return (_packets(ffprobe, info.path, i, ["-ignore_editlist", "1"]) >= header
                and frames == _packets(ffprobe, info.path, i))
    except (ProbeError, OSError):       # not an MP4 / MOV file
        return False


def source_problems(info: MediaInfo, audio: Sequence[Dict[str, Any]], d: Decoded, ffprobe: str) -> List[str]:
    out = [_error_text(d.errors)] if d.errors else []
    if not d.video.frames:
        return out + ["一帧画面都解不出来"]
    tol = tolerance(info)
    header = int(to_float(info.video.get("nb_frames")))
    trimmed = 0 < d.video.frames < header and not d.errors and _trimmed(ffprobe, info, d.video.frames, header)
    if d.video.frames < header and not trimmed:
        out.append(f"只解出 {d.video.frames} 帧，文件头写的是 {header} 帧")
    want = _stream_seconds(info.video)
    if want:
        # variable frame rate: the last frame may be shown for long, which only the header knows
        if d.video.length < want - tol and not (info.is_vfr and header):
            out.append(f"画面只解出 {d.video.length:.2f} 秒，文件头写的是 {want:.2f} 秒")
    elif not any(s.get("codec_type") == "subtitle" for s in info.streams):
        got = max(t.end for t in [d.video, *d.audio]) - min(t.start for t in [d.video, *d.audio] if t.frames)
        if got < info.duration - tol:
            out.append(f"只解出 {got:.2f} 秒，文件头写的是 {info.duration:.2f} 秒")
    for k, (s, t) in enumerate(zip(audio, d.audio), 1):
        want = _stream_seconds(s)
        if not t.frames or t.length < want - tol:
            out.append(f"音轨 {k} 只解出 {t.length:.2f} 秒，文件头写的是 {want:.2f} 秒")
    return out


def check_source(ffmpeg: str, ffprobe: str, info: MediaInfo, audio: Sequence[Dict[str, Any]],
                 cancel=None) -> Tuple[Decoded, List[str]]:
    """Decode an original completely. Any problem means it is damaged (or still being copied)."""
    secs = 0.0
    for gpu in _decoders(ffmpeg, info):
        d = decode(ffmpeg, info.path, info, audio, gpu, cancel)
        problems = source_problems(info, audio, d, ffprobe)
        secs += d.seconds
        if not problems:
            break
    d.seconds = secs
    return d, problems


# ---------------------------------------------------------------------- streams
def has_cover(info: MediaInfo) -> bool:
    """A cover picture is a tag in the file; FFmpeg shows it as a video stream."""
    return any(s.get("codec_type") == "video" and first_video_stream([s]) is None for s in info.streams)


def gyro_track(info: MediaInfo) -> Optional[Dict[str, Any]]:
    """The GoPro data track, or None."""
    return next((s for s in info.streams if str(s.get("codec_tag_string") or "").lower() == GPMD), None)


def same_gyro(ffmpeg: str, src: MediaInfo, out: MediaInfo) -> bool:
    """Is the GoPro data track in both files, byte for byte? Fast: the pictures are skipped, not read."""
    def digest(info: MediaInfo) -> str:
        track = gyro_track(info)
        if track is None:
            return ""
        r = run([ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-i", str(info.path), "-map", f"0:{track['index']}",
                 "-c", "copy", "-f", "hash", "-hash", "md5", "-"])
        return r.stdout.strip() if r.returncode == 0 else ""
    a = digest(src)
    return bool(a) and a == digest(out)


def stream_plan(info: MediaInfo, drop: Sequence[str]) -> Tuple[List[str], List[Dict[str, Any]], List[str]]:
    """(dropped on purpose, subtitle streams to keep, streams that cannot be kept) for everything that is not
    audio or the main video. drop = settings.json streams.drop. Timecode is kept by FFmpeg by itself;
    the GoPro data track is up to the option gopro_data (gyro_track)."""
    allowed = {str(x).lower() for x in drop}
    dropped, subs, bad = [], [], []
    for s in info.streams:
        kind = s.get("codec_type")
        if kind == "audio" or s.get("index") == info.video.get("index"):
            continue
        codec = str(s.get("codec_name") or "").lower()
        tag = str(s.get("codec_tag_string") or "").lower()
        if tag in ("tmcd", GPMD):
            continue
        if kind == "video":
            # what first_video_stream() passes over is a picture, not a second video
            name, label = ("video", f"第二条视频轨（{codec}）") if first_video_stream([s]) else (COVER, COVER_LABEL)
        elif kind == "subtitle":
            name, label = codec, f"字幕轨（{codec or tag}）"
            if codec in TEXT_SUBTITLES and not {codec, tag} & allowed:
                subs.append(s)
                continue
        else:
            name = tag if tag and not tag.startswith("[0]") else codec or kind or "?"
            label = f"数据轨（{name}）"
        (dropped if {name, codec, tag} & allowed else bad).append(label)
    return dropped, subs, bad


# ---------------------------------------------------------------------- the finished file
def header_problems(src: MediaInfo, out: MediaInfo, audio: Sequence[Dict[str, Any]], subtitles: int,
                    chroma: str = "420") -> List[str]:
    """Properties that must be the same, as far as the original states them. chroma: what the encode used."""
    p: List[str] = []
    size = lambda i: (int(to_float(i.video.get("width"))), int(to_float(i.video.get("height"))))
    if size(src) != size(out):
        p.append("分辨率不一致：源 {}x{} / 输出 {}x{}".format(*size(src), *size(out)))
    if abs(((src.rotation - out.rotation) + 180) % 360 - 180) > 0.5:
        p.append(f"旋转标记不一致：源 {src.rotation:g}° / 输出 {out.rotation:g}°")
    if out.bit_depth != OUTPUT_BITS:
        p.append(f"位深是 {out.bit_depth}-bit，应为 {OUTPUT_BITS}-bit")
    if out.chroma != chroma:
        p.append(f"色度是 {':'.join(out.chroma)}，应为 {':'.join(chroma)}")
    for key, label in (("color_primaries", "色域"), ("color_transfer", "传递函数"),
                       ("color_space", "矩阵"), ("color_range", "范围")):
        a, b = src.color(key), out.color(key)
        if (a and a != b) or (key == "color_range" and not a and b == "pc"):       # no range stated = limited
            p.append(f"色彩标签不一致：{label} 源 {a or '无'} / 输出 {b or '无'}")
    if src.mastering and not out.mastering:
        p.append("HDR10 母版显示元数据（mastering display）没有写进输出")
    if src.content_light and not out.content_light:
        p.append("HDR10 MaxCLL/MaxFALL 没有写进输出")
    if len(audio) != len(out.audio):
        p.append(f"音轨数量不一致：应有 {len(audio)} 条，输出 {len(out.audio)} 条")
    else:
        for k, (a, b) in enumerate(zip(audio, out.audio), 1):
            if to_float(a.get("channels")) != to_float(b.get("channels")):
                p.append(f"音轨 {k} 声道数不一致：源 {a.get('channels')} / 输出 {b.get('channels')}")
    kinds = lambda i, kind: sum(1 for s in i.streams if s.get("codec_type") == kind)
    if kinds(out, "subtitle") != subtitles:
        p.append(f"字幕轨数量不一致：应有 {subtitles} 条，输出 {kinds(out, 'subtitle')} 条")
    videos = sum(1 for s in out.streams if first_video_stream([s]))       # without cover pictures
    if videos != 1:
        p.append(f"输出有 {videos} 条视频轨，应为 1 条")
    has_tc = lambda i: any(str(s.get("codec_tag_string")).lower() == "tmcd" for s in i.streams)
    if has_tc(src) and not has_tc(out):
        p.append("时间码轨丢失")
    return p


def decoded_problems(src: MediaInfo, a: Decoded, b: Decoded) -> List[str]:
    """The decoded output against the decoded original: number of frames, lengths, audio against video."""
    out = [_error_text(b.errors)] if b.errors else []
    tol = tolerance(src)
    if abs(a.video.frames - b.video.frames) > (VFR_FRAMES if src.is_vfr else 0):
        out.append(f"帧数不一致：源 {a.video.frames} / 输出 {b.video.frames}")
    if abs(a.video.length - b.video.length) > tol:
        out.append(f"时长不一致：源 {a.video.length:.3f} 秒 / 输出 {b.video.length:.3f} 秒")
    for k, (x, y) in enumerate(zip(a.audio, b.audio), 1):
        if abs(x.length - y.length) > tol:
            out.append(f"音轨 {k} 时长不一致：源 {x.length:.3f} 秒 / 输出 {y.length:.3f} 秒")
        shift = (y.start - b.video.start) - (x.start - a.video.start)
        if abs(shift) > tol:
            out.append(f"音轨 {k} 和画面错开了 {shift:+.3f} 秒")
    return out


def check_output(ffmpeg: str, src: MediaInfo, source: Decoded, out: MediaInfo, cancel=None) -> Tuple[float, List[str]]:
    """Decode a finished file completely: (seconds it took, problems)."""
    secs, problems = 0.0, []
    for gpu in _decoders(ffmpeg, out):
        d = decode(ffmpeg, out.path, out, out.audio, gpu, cancel)
        problems = decoded_problems(src, source, d)
        secs += d.seconds
        if not problems:
            break
    return secs, problems


def same_bytes(a: Path, b: Path, cancel=None) -> bool:
    """Is a copy identical to its original?"""
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            if cancel is not None and cancel.cancelled:
                raise KeyboardInterrupt
            x, y = fa.read(1 << 22), fb.read(1 << 22)
            if x != y:
                return False
            if not x:
                return True
