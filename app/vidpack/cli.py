"""Command-line shell around the core engine. Only this layer prints."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__, options
from .core import backends
from .core.config import ConfigError, load_presets, load_settings
from .core.events import (ERROR, SUCCESS, WARNING, BatchPlanned, CancelToken, Event, FileFinished,
                          FileProgress, FileStarted, LogEvent, Reporter)
from .core.pipeline import JobOptions
from .core.predict import make_runner
from .core.tools import ToolNotFound, find_tools

COLORS = {"debug": "\033[90m", "info": "\033[37m", SUCCESS: "\033[92m", WARNING: "\033[93m",
          ERROR: "\033[91m", "cyan": "\033[96m"}
RESET = "\033[0m"


class ConsoleRenderer:
    def __init__(self, color: bool = True):
        self.color = color
        self._progress_shown = False

    def _c(self, key: str, text: str) -> str:
        return f"{COLORS.get(key, '')}{text}{RESET}" if self.color else text

    def _clear_progress(self):
        if self._progress_shown:
            print("\r" + " " * 78 + "\r", end="", flush=True)
            self._progress_shown = False

    def __call__(self, ev: Event):
        if isinstance(ev, FileProgress):
            eta = ""
            if ev.eta_seconds is not None:
                m, s = divmod(int(ev.eta_seconds), 60)
                eta = f"  剩余 {m}:{s:02d}"
            bar_len = 30
            filled = int(ev.fraction * bar_len)
            bar = "#" * filled + "-" * (bar_len - filled)
            print(f"\r  [{bar}] {ev.fraction * 100:5.1f}%  {ev.speed:>7}{eta}   ", end="", flush=True)
            self._progress_shown = True
            return
        self._clear_progress()
        if isinstance(ev, LogEvent):
            print(self._c(ev.level, ev.message), flush=True)
        elif isinstance(ev, FileStarted):
            print(self._c("cyan", f"\n[{ev.index}/{ev.total}] {ev.source.name}  →  {ev.output.name}"))
            print(f"  {ev.description}", flush=True)
        elif isinstance(ev, BatchPlanned):
            pass
        elif isinstance(ev, FileFinished):
            pass


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="vidpack",
        description="批量压缩视频用于长期归档（HEVC/AV1 10-bit，保留 HDR 和元数据，原文件不动）。")
    options.add_arguments(ap)        # every user-facing option, from vidpack/options.py
    ap.add_argument("--type", dest="force_type", choices=["SDR", "HDR", "HLG", "DV", "LOG"],
                    help="强制指定所有文件的类型（用于识别不了的 Log 素材等）")
    ap.add_argument("--dry-run", action="store_true", help="只显示文件名计划，不压缩")
    ap.add_argument("--check", action="store_true", help="显示找到的工具和 GPU 编码器是否可用，然后退出")
    ap.add_argument("--settings", type=Path,
                    help="另一个设置文件，叠加在 app/settings.json 和 settings.local.json 之上（只写要改的键）")
    ap.add_argument("--presets", type=Path, help="presets.json 路径")
    ap.add_argument("--no-color", action="store_true", help="不使用彩色输出")
    ap.add_argument("--version", action="version", version=f"vidpack {__version__}")
    return ap


def options_from_args(args: argparse.Namespace) -> JobOptions:
    """Command-line arguments -> engine options. The menu and the GUI go through here too."""
    try:
        kw = options.job_kwargs(args)
    except ValueError as e:
        raise SystemExit(str(e))
    return JobOptions(**kw, force_type=args.force_type, dry_run=args.dry_run)


def parse_range(text):
    try:
        return options.parse_range(text)
    except ValueError as e:
        raise SystemExit(str(e))


def _prepare_console():
    if os.name == "nt":
        os.system("")    # enable ANSI colours
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv=None) -> int:
    _prepare_console()
    args = build_parser().parse_args(argv)
    console = ConsoleRenderer(color=not args.no_color)
    try:
        settings = load_settings(args.settings)
        presets = load_presets(args.presets)
        tools = find_tools(settings)
    except (ConfigError, ToolNotFound) as e:
        console(LogEvent(ERROR, str(e)))
        return 2

    if args.check:
        print(tools.describe())
        for codec in ("hevc", "av1"):
            for b in backends.GPU_BACKENDS:
                err = b.check(tools, codec)
                status = console._c(SUCCESS, "可用") if not err else console._c(WARNING, err)
                print(f"{b.label} {codec}: {status}")
        return 0

    opts = options_from_args(args)
    cancel = CancelToken()
    runner = make_runner(opts, settings, presets, tools, Reporter(console), cancel)
    try:
        summary = runner.run()
    except KeyboardInterrupt:
        console(LogEvent(WARNING, "已停止。"))
        return 130
    except (OSError, ValueError, RuntimeError, ConfigError) as e:
        console(LogEvent(ERROR, str(e)))
        return 2
    if summary.cancelled:
        return 130
    return 1 if any(r.status in ("失败", "成品检查失败") for r in summary.results) else 0
