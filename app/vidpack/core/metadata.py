"""Metadata after encoding: ExifTool tag copy, file-system times, and a before/after check."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from .exiftool import ExifTool
from .naming import parse_datetime
from .probe import MediaInfo

# Source tags never copied: they describe the old file / a JPEG thumbnail, not the new video.
EXCLUDE = ["--Track*:all", "--Orientation", "--ImageWidth", "--ImageHeight", "--BitsPerSample",
           "--YCbCrSubSampling", "--YCbCrPositioning", "--ThumbnailImage", "--PreviewImage",
           "--MajorBrand", "--MinorVersion", "--CompatibleBrands"]   # container brand of the old file

# MP4 cannot store EXIF / maker-note groups, so camera tags are also mapped into XMP and
# QuickTime Keys (read by Apple Photos, Premiere, Resolve, Windows Explorer).
MAP_TO_XMP = ["-XMP-tiff:all<all", "-XMP-exif:all<all", "-XMP-exifEX:all<all", "-XMP-aux:all<all",
              "-Keys:Make<Make", "-Keys:Model<Model",
              "-Keys:CreationDate<DateTimeOriginal", "-Keys:CreationDate<SubSecDateTimeOriginal",
              "-Keys:GPSCoordinates<GPSPosition"]


def copy_tags(et: ExifTool, src: Path, dst: Path, map_to_xmp: bool = True, tag: Optional[str] = None) -> Optional[str]:
    """exiftool -tagsFromFile src -all:all -overwrite_original dst (+ mappings). None if OK, else error.
    tag: the processing tag, written in the same go."""
    # Mappings come first: in ExifTool the later copy wins, so tags the source already has in
    # the same group (e.g. an iPhone's Keys:GPSCoordinates with altitude) override the mapping.
    args = ["-m", "-q", "-q", "-tagsFromFile", os.path.abspath(src)]
    if map_to_xmp:
        args += MAP_TO_XMP
    args += ["-all:all", *EXCLUDE]
    if tag:
        args.append(f"-Keys:Vidpack={tag}")
    return _write(et, args, dst, own_keys=bool(tag))


def remove_tag(et: ExifTool, dst: Path) -> Optional[str]:
    """Take the processing tag out again. None if OK, else error."""
    return _write(et, ["-m", "-q", "-q", "-Keys:Vidpack="], dst, own_keys=True)


def _write(et: ExifTool, args: List[str], dst: Path, own_keys: bool) -> Optional[str]:
    try:
        code, out, err = et.execute([*args, "-overwrite_original", os.path.abspath(dst)], timeout=1800, own_keys=own_keys)
    except (OSError, RuntimeError, ValueError) as e:
        return str(e)
    if code != 0:
        return (err or out).strip().splitlines()[-1] if (err or out).strip() else f"exit code {code}"
    return None


def set_file_times(dst: Path, src_stat: os.stat_result):
    """Copy modified time (all platforms) and creation time (Windows) from the source."""
    os.utime(dst, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes
    created = getattr(src_stat, "st_birthtime", src_stat.st_ctime)
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    handle = k32.CreateFileW(str(dst), 0x100, 0, None, 3, 0x80, None)  # FILE_WRITE_ATTRIBUTES, OPEN_EXISTING
    if not handle or handle == wintypes.HANDLE(-1).value:
        return
    try:
        ticks = int(created * 10_000_000) + 116444736000000000   # Unix seconds -> FILETIME
        ft = wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
        k32.SetFileTime(handle, ctypes.byref(ft), None, None)
    finally:
        k32.CloseHandle(handle)


# ---------------- before / after check ----------------

@dataclass
class KeyMeta:
    capture: Optional[str] = None     # ISO time with offset when known
    gps: Optional[str] = None
    make: Optional[str] = None
    model: Optional[str] = None


def _gps_from(tags: Dict[str, object], ff: Dict[str, str]) -> Optional[str]:
    for k, v in tags.items():
        name = k.split(":", 1)[-1]
        if name in ("GPSCoordinates", "GPSPosition") and v:
            return str(v)
    for k, v in tags.items():
        if k.split(":", 1)[-1] == "GPSLatitude" and v:
            return str(v)
    loc = ff.get("com.apple.quicktime.location.ISO6709") or ff.get("location")
    return loc or None


def key_meta(tags: Dict[str, object], ff_tags: Dict[str, str]) -> KeyMeta:
    def tag(*names):
        for n in names:
            for k, v in tags.items():
                if (k == n or k.split(":", 1)[-1] == n) and v not in (None, ""):
                    return str(v)
        return None

    capture = None
    for cand in (ff_tags.get("com.apple.quicktime.creationdate"), tag("Keys:CreationDate"),
                 tag("SubSecDateTimeOriginal"), tag("DateTimeOriginal")):
        dt = parse_datetime(cand or "")
        if dt:
            capture = dt.replace(microsecond=0).isoformat()
            break
    make = ff_tags.get("com.apple.quicktime.make") or tag("Keys:Make", "Make")
    model = ff_tags.get("com.apple.quicktime.model") or tag("Keys:Model", "Model")
    return KeyMeta(capture, _gps_from(tags, ff_tags), make, model)


def compare(src: KeyMeta, dst: KeyMeta) -> List[str]:
    """Human-readable list of key metadata present in the source but missing / different in the output."""
    problems = []
    if src.capture and not dst.capture:
        problems.append(f"拍摄时间丢失（源：{src.capture}）")
    elif src.capture and dst.capture and src.capture[:16] != dst.capture[:16]:
        problems.append(f"拍摄时间不一致（源 {src.capture}，输出 {dst.capture}）")
    if src.gps and not dst.gps:
        problems.append("GPS 位置丢失")
    elif src.gps and dst.gps and src.gps != dst.gps:
        problems.append(f"GPS 不一致（源 {src.gps}，输出 {dst.gps}）")
    if src.make and not dst.make:
        problems.append(f"品牌丢失（{src.make}）")
    if src.model and not dst.model:
        problems.append(f"型号丢失（{src.model}）")
    return problems
