"""Capture time detection and output file names (YYMMDD_HHMMSS_SRC_TYPE_ORI_SIZE[_CMP])."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Sequence, Set

from .probe import MediaInfo

MTIME = "文件修改时间"
CMP = "CMP"                         # in the name of a video FFmpeg has encoded: do not compress it again
INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass
class CaptureTime:
    local: datetime                 # naive wall-clock time used in the file name
    aware: Optional[datetime]       # same moment with its UTC offset, when known
    source: str                     # where it came from (for the log / CSV)
    text: str = ""                  # time as written in the name, when it is not local's: 0956, N001
    numbered: bool = False          # no usable time: the name gets a number, only the date of local counts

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
    return CaptureTime(loc.replace(tzinfo=None), loc, MTIME)


_DATE = re.compile(r"(\d{4}-\d{2}-\d{2}|\d{8}|\d{6})(?![0-9])")
_NAMED = re.compile(r"\d{6}_(\d{6}|\d{4})[a-z]*_[A-Z0-9]{3}_(?:SDR|HDR|HLG|DV|LOG)(?![A-Za-z0-9])")


def name_date(name: str) -> Optional[datetime]:
    """The date a file or folder name starts with: 260717, 20260717 or 2026-07-17."""
    m = _DATE.match(name)
    if not m:
        return None
    digits = m[1].replace("-", "")
    try:
        day = datetime.strptime(digits, "%y%m%d" if len(digits) == 6 else "%Y%m%d")
    except ValueError:
        return None
    return day if _valid(day) else None


def _name_time(stem: str, day: datetime) -> Optional[CaptureTime]:
    """The time in a name of ours (..._0956_R62_SDR, ..._095603_R62_SDR_HOR_UHD). Other digits may be anything."""
    m = _NAMED.match(stem)
    try:
        t = datetime.strptime(m[1], "%H%M%S" if len(m[1]) == 6 else "%H%M") if m else None
    except ValueError:
        t = None
    return CaptureTime(day.replace(hour=t.hour, minute=t.minute, second=t.second), None, "原名里的时间", m[1]) \
        if t else None


def name_time(info: MediaInfo, shot: CaptureTime, folders: Sequence[str] = ()) -> CaptureTime:
    """What goes into the name. A date the name already has stays. The modification time is never passed off as
    a capture time: such files get a number, with the date of the name, else of a folder (nearest first)."""
    stem, real = info.path.stem, shot.source != MTIME
    day = name_date(stem)
    if day:
        old = _name_time(stem, day)
        if real and shot.local.date() == day.date():
            short = old and len(old.text) == 4 and old.text != shot.local.strftime("%H%M")
            return old if short else shot
        if old:
            return old
        why = "原名的日期和拍摄时间不是同一天" if real else "没有拍摄时间"
        return CaptureTime(day, None, f"{why}，日期取自原名", numbered=True)
    if real:
        return shot
    for f in folders:
        day = name_date(f)
        if day:
            return CaptureTime(day, None, "没有拍摄时间，日期取自文件夹名", numbered=True)
    return CaptureTime(shot.local, shot.aware, "没有拍摄时间，日期取自文件修改时间", numbered=True)


def orientation(info: MediaInfo) -> str:
    """HOR / VRT as shown on the screen; "" for a square."""
    w, h = info.display_size
    return "HOR" if w > h else "VRT" if h > w else ""


def size_mark(info: MediaInfo) -> str:
    short = min(info.display_size)
    return next((mark for least, mark in ((2160, "UHD"), (1440, "QHD"), (1080, "FHD")) if short >= least), "LOW")


def made_by_ffmpeg(info: MediaInfo) -> bool:
    """Did FFmpeg encode the picture? (Lavf, in the container only, may be a plain copy.)"""
    tags = {k.lower(): v for k, v in (info.video.get("tags") or {}).items()}
    return str(tags.get("encoder", "")).startswith("Lavc")


def render_name(template: str, when: datetime, src: str, typ: str, naming: Dict, time_text: str = "",
                ori: str = "", size: str = "", cmp: str = "") -> str:
    if naming.get("omit_sdr") and typ == "SDR":
        typ = ""
    fields = {
        "date": when.strftime(naming.get("date_format", "%y%m%d")),
        "time": time_text or when.strftime(naming.get("time_format", "%H%M%S")),
        "src": src,
        "type": typ,
        "ori": ori,
        "size": size,
        "cmp": cmp,
    }
    try:
        name = template.format(**fields)
    except (KeyError, IndexError, ValueError) as e:
        raise ValueError(f"文件名模板无效：{template}（{e}）")
    name = INVALID_CHARS.sub("-", name)
    name = re.sub(r"([_\-. ])[_\-. ]+", r"\1", name)       # collapse separators left by empty fields
    return name.strip("_-. ") or "video"


_SECOND = re.compile(r"(\d{6}_\d{6})([a-z]*)(?=_|$)")
_NUMBER = re.compile(r"(\d{6}_N)(\d{3,})(?=_|$)", re.IGNORECASE)
_CMP_PART = re.compile(rf"_{CMP}(?=_|$)", re.IGNORECASE)


def without_cmp(stem: str) -> str:
    return _CMP_PART.sub("", stem)


def core(stem: str) -> str:
    """A name without what only tells files apart (letter, number, _2) and without CMP."""
    s = _NUMBER.sub(r"\1", _SECOND.sub(r"\1", without_cmp(stem), count=1), count=1)
    return re.sub(r"_\d{1,3}$", "", s).lower()


def _letters(n: int) -> str:
    """1 -> "" (the first file of a second), 2 -> b, 26 -> z, 27 -> aa."""
    text = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        text = chr(97 + r) + text
    return "" if text == "a" else text


def dedupe(base: str, taken: Set[str]) -> str:
    """The first free name from base on. taken: lower-case stems. 095603 -> 095603b, N001 -> N002 (a number is
    used once per folder), anything else -> _2. A file with CMP and one without do not share a name either."""
    m = _NUMBER.match(base)
    if m:
        used = {int(x[2]) for x in (_NUMBER.match(t) for t in taken if not t.endswith(".partial")) if x}
        n = int(m[2])
        while n in used:
            n += 1
        return f"{m[1]}{n:03d}{base[m.end():]}"
    used = {without_cmp(t) for t in taken}
    m = _SECOND.match(base)
    n = 1
    if m:
        while _letters(n) != m[2]:
            n += 1
    name = base
    while without_cmp(name).lower() in used:
        n += 1
        name = f"{m[1]}{_letters(n)}{base[m.end():]}" if m else f"{base}_{n}"
    return name
