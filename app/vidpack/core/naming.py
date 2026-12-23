"""Capture time detection and output file names (YYMMDD_HHMM_SRC_TYPE)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Set

from .probe import MediaInfo

INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass
class CaptureTime:
    local: datetime                 # naive wall-clock time used in the file name
    aware: Optional[datetime]       # same moment with its UTC offset, when known
    source: str                     # where it came from (for the log / CSV)

    def iso(self) -> str:
        return (self.aware or self.local).isoformat(timespec="seconds")


def _valid(dt: datetime) -> bool:
    return 1990 <= dt.year <= 2100


def parse_datetime(text: str) -> Optional[datetime]:
    """Parse ISO 8601 ('2026-12-17T14:30:00+0800', '...Z') and EXIF ('2026:12:17 14:30:00+09:00')."""
    if not text:
        return None
    s = str(text).strip()
    m = re.match(r"(\d{4})[-:](\d{2})[-:](\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?(\.\d+)?\s*(Z|[+-]\d{2}:?\d{2})?", s)
    if not m:
        return None
    y, mo, d, h, mi, sec = (int(x) if x else 0 for x in m.groups()[:6])
    try:
        dt = datetime(y, mo, d, h, mi, sec)
    except ValueError:
        return None
    tz = m.group(8)
    if tz:
        if tz == "Z":
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            sign = 1 if tz[0] == "+" else -1
            digits = tz[1:].replace(":", "")
            off = timedelta(hours=int(digits[:2]), minutes=int(digits[2:4]))
            dt = dt.replace(tzinfo=timezone(sign * off))
    return dt if _valid(dt) else None


def _with_offset(dt: datetime, offset_text) -> datetime:
    if dt.tzinfo or not offset_text:
        return dt
    probe = parse_datetime(f"2000-01-01T00:00:00{offset_text}")
    return dt.replace(tzinfo=probe.tzinfo) if probe and probe.tzinfo else dt


def _local_time(seconds: float) -> datetime:
    """Unix seconds -> local time. Windows cannot convert times around or before 1970 (files unpacked
    without a date): those use this computer's current UTC offset."""
    utc = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
    try:
        return utc.astimezone()
    except (OSError, OverflowError, ValueError):
        return utc.astimezone(datetime.now().astimezone().tzinfo)


def capture_time(info: MediaInfo, device_code: str = "", settings: Optional[Dict] = None) -> CaptureTime:
    settings = settings or {}

    # 1) Apple creationdate: local time with its own offset
    apple = parse_datetime(info.ff_tag("com.apple.quicktime.creationdate")) \
        or parse_datetime(str(info.exif_tag("Keys:CreationDate", "QuickTime:CreationDate") or ""))
    if apple:
        return CaptureTime(apple.replace(tzinfo=None), apple if apple.tzinfo else None, "Apple creationdate")

    # 2) EXIF DateTimeOriginal (Canon, Fujifilm...): camera wall clock, offset if recorded
    for tag, off_tag in (("Composite:SubSecDateTimeOriginal", None),
                         ("ExifIFD:DateTimeOriginal", "ExifIFD:OffsetTimeOriginal"),
                         ("DateTimeOriginal", "OffsetTimeOriginal"),
                         ("XMP-exif:DateTimeOriginal", None)):
        dt = parse_datetime(str(info.exif_tag(tag) or ""))
        if dt:
            dt = _with_offset(dt, info.exif_tag(off_tag) if off_tag else None)
            return CaptureTime(dt.replace(tzinfo=None), dt if dt.tzinfo else None, f"EXIF {tag.split(':')[-1]}")

    # 3) QuickTime creation_time: UTC by spec -> local time of this computer
    ct = parse_datetime(info.ff_tag("creation_time")) or parse_datetime(str(info.video.get("tags", {}).get("creation_time", "")))
    if ct:
        local_codes = set(settings.get("creation_time_is_local", {}).get("codes", []))
        if device_code in local_codes:
            return CaptureTime(ct.replace(tzinfo=None), None, "creation_time（按本地时间）")
        if ct.tzinfo is None:
            ct = ct.replace(tzinfo=timezone.utc)
        loc = ct.astimezone()
        return CaptureTime(loc.replace(tzinfo=None), loc, "creation_time（UTC→本地）")

    # 4) File modification time
    loc = _local_time(info.mtime)
    return CaptureTime(loc.replace(tzinfo=None), loc, "文件修改时间")


def render_name(template: str, when: datetime, src: str, typ: str, naming: Dict) -> str:
    if naming.get("omit_sdr") and typ == "SDR":
        typ = ""
    fields = {
        "date": when.strftime(naming.get("date_format", "%y%m%d")),
        "time": when.strftime(naming.get("time_format", "%H%M")),
        "src": src,
        "type": typ,
    }
    try:
        name = template.format(**fields)
    except (KeyError, IndexError, ValueError) as e:
        raise ValueError(f"文件名模板无效：{template}（{e}）")
    name = INVALID_CHARS.sub("-", name)
    name = re.sub(r"([_\-. ])[_\-. ]+", r"\1", name)       # collapse separators left by empty fields
    return name.strip("_-. ") or "video"


def dedupe(base: str, taken: Set[str], fmt: str = "_{n}") -> str:
    """base, base_2, base_3 ... first one not in taken (case-insensitive)."""
    if base.lower() not in taken:
        return base
    n = 2
    while f"{base}{fmt.format(n=n)}".lower() in taken:
        n += 1
    return f"{base}{fmt.format(n=n)}"
