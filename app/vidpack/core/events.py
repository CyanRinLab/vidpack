"""Events the engine emits, and the small plumbing to deliver them.

A shell (CLI, GUI) passes a callback to Reporter; the engine never prints.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

DEBUG, INFO, SUCCESS, WARNING, ERROR = "debug", "info", "success", "warning", "error"


class Event:
    """Base class for everything the engine reports."""


@dataclass
class LogEvent(Event):
    level: str
    message: str


@dataclass
class BatchPlanned(Event):
    total: int          # video files found
    to_encode: int      # files that will be encoded this run
    already_done: int   # files skipped because the manifest says they are done


@dataclass
class FileStarted(Event):
    index: int          # 1-based position among the files being encoded
    total: int
    source: Path
    output: Path
    description: str    # one line: source format -> encoder settings


@dataclass
class FileProgress(Event):
    index: int
    fraction: float             # 0..1
    speed: str = ""             # ffmpeg "speed=" value, e.g. "2.31x"
    fps: float = 0.0
    eta_seconds: Optional[float] = None


@dataclass
class FileFinished(Event):
    index: int
    result: "FileResult"


@dataclass
class BatchFinished(Event):
    summary: "BatchSummary"


# Status values (also used in the CSV report)
ST_OK, ST_SKIPPED, ST_FAILED, ST_LARGER, ST_CANCELLED = "成功", "跳过", "失败", "比原文件大", "已取消"
ST_CHECK = "成品检查失败"               # encoded, but the result was not acceptable


@dataclass
class FileResult:
    source: Path
    rel_source: str
    output: Optional[Path] = None
    out_name: str = ""
    device: str = ""
    hdr_type: str = ""
    encoder: str = ""
    in_size: int = 0
    out_size: int = 0
    seconds: float = 0.0
    status: str = ST_OK
    notes: List[str] = field(default_factory=list)
    quality: Optional[int] = None        # quality value actually used (CQ / CRF)
    q_note: str = ""                     # where it came from: "预设" / "自动，试 3 次" / "HDR 跳过" ...

    @property
    def ratio(self) -> Optional[float]:
        return self.out_size / self.in_size if self.in_size and self.out_size else None


@dataclass
class PredictResult(FileResult):
    """One file of a prediction run. quality = the predicted q, out_size = the ESTIMATED output size,
    status 成功 = predicted, 跳过 = not predicted (q_note says why)."""
    camera: str = ""
    resolution: str = ""
    duration: float = 0.0
    limit: str = ""                      # the segment that kept the q from going higher
    reused: bool = False                 # taken over from an earlier prediction, nothing measured


@dataclass
class BatchSummary:
    results: List[FileResult]
    seconds: float
    output_dir: Path
    history_csv: Optional[Path] = None
    cancelled: bool = False
    input_dir: Optional[Path] = None
    totals: tuple = (0, 0, 0)      # all finished outputs in the manifest: (files, source bytes, output bytes)
    test_mode: bool = False
    predict: bool = False                  # a prediction run: results are PredictResult, no output files
    report: Optional[Path] = None          # its table in logs/predictions/
    table: Optional[tuple] = None          # (heads, rows) of that table, as text

    def count(self, status: str) -> int:
        return sum(1 for r in self.results if r.status == status)


EventCallback = Callable[[Event], None]


class CancelToken:
    """Set from another thread (e.g. a GUI Stop button) to stop after killing ffmpeg."""

    def __init__(self):
        self._ev = threading.Event()

    def cancel(self):
        self._ev.set()

    @property
    def cancelled(self) -> bool:
        return self._ev.is_set()


class Reporter:
    """Fans events out to any number of callbacks (console, log file, GUI...)."""

    def __init__(self, *callbacks: EventCallback):
        self._callbacks: List[EventCallback] = list(callbacks)

    def subscribe(self, cb: EventCallback):
        self._callbacks.append(cb)

    def unsubscribe(self, cb: EventCallback):
        if cb in self._callbacks:
            self._callbacks.remove(cb)

    def emit(self, event: Event):
        for cb in list(self._callbacks):
            cb(event)

    def log(self, level: str, message: str):
        self.emit(LogEvent(level, message))

    def debug(self, msg: str):
        self.log(DEBUG, msg)

    def info(self, msg: str):
        self.log(INFO, msg)

    def success(self, msg: str):
        self.log(SUCCESS, msg)

    def warning(self, msg: str):
        self.log(WARNING, msg)

    def error(self, msg: str):
        self.log(ERROR, msg)
