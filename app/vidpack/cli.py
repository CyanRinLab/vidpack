"""Command-line shell around the core engine. Only this layer prints."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__
from .core import backends
from .core.config import ConfigError, load_presets, load_settings
from .core.events import (ERROR, SUCCESS, WARNING, BatchPlanned, CancelToken, Event, FileFinished,
                          FileProgress, FileStarted, LogEvent, Reporter)
from .core.pipeline import BatchRunner, JobOptions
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
    ap.add_argument("input", nargs="?", type=Path,
                    help="输入文件夹（递归扫描子文件夹）。不写 = 项目里的 input/，结果放进 output/")
    ap.add_argument("-o", "--output", type=Path,
                    help="输出文件夹（默认：不写输入时是 output/，写了输入时是它旁边的 <名>_vidpack）")
    ap.add_argument("--mode", choices=["gpu", "cpu"], default="gpu",
                    help="gpu = NVENC，快（默认）；cpu = x265/SVT-AV1，体积最小但很慢")
    ap.add_argument("--codec", choices=["hevc", "av1"], default="hevc", help="默认 hevc；av1 需要较新的设备播放")
    ap.add_argument("--quality-offset", type=int, default=0, help="+ = 更小/质量更低，- = 更大/质量更高")
    ap.add_argument("--test-seconds", type=int, default=0, help=">0：每个文件只压前 N 秒（不记入断点清单）")
    ap.add_argument("--discard-larger", action="store_true", default=None,
                    help="压完不比原文件小就删除输出，并记录下来避免下次重压")
    ap.add_argument("--keep-larger", dest="discard_larger", action="store_false", default=None,
                    help="压完比原文件大也保留输出（只警告），覆盖 settings.json 的设置")
    ap.add_argument("--redo-changed", action="store_true",
                    help="已完成的文件如果当时用的编码设置不同，就重新压")
    ap.add_argument("--type", dest="force_type", choices=["SDR", "HDR", "HLG", "DV", "LOG"],
                    help="强制指定所有文件的类型（用于识别不了的 Log 素材等）")
    ap.add_argument("--dry-run", action="store_true", help="只显示文件名计划，不压缩")
    ap.add_argument("--check", action="store_true", help="显示找到的工具和 GPU 编码器是否可用，然后退出")
    ap.add_argument("--settings", type=Path, help="settings.json 路径")
    ap.add_argument("--presets", type=Path, help="presets.json 路径")
    ap.add_argument("--no-color", action="store_true", help="不使用彩色输出")
    ap.add_argument("--pause", action="store_true", help="结束后等按任意键再关闭窗口（双击 .cmd 用）")
    ap.add_argument("--version", action="version", version=f"vidpack {__version__}")
    return ap


def options_from_args(args: argparse.Namespace) -> JobOptions:
    """Command-line arguments -> engine options. The menu goes through here too."""
    return JobOptions(
        input_dir=args.input, output_dir=args.output, mode=args.mode, codec=args.codec,
        quality_offset=args.quality_offset, test_seconds=max(0, args.test_seconds),
        discard_larger=args.discard_larger, redo_changed=args.redo_changed,
        force_type=args.force_type, dry_run=args.dry_run)


def _prepare_console():
    if os.name == "nt":
        os.system("")    # enable ANSI colours
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _wait_for_key():
    """Keep a double-clicked console window open. Skipped when not attached to a console."""
    if not (sys.stdin and sys.stdin.isatty() and sys.stdout.isatty()):
        return
    print("\n按任意键关闭窗口……", end="", flush=True)
    try:
        import msvcrt
        msvcrt.getch()
    except ImportError:
        input()
    print()


def main(argv=None) -> int:
    _prepare_console()
    args = build_parser().parse_args(argv)
    try:
        return _main(args)
    finally:
        if args.pause:
            _wait_for_key()


def _main(args) -> int:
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
    runner = BatchRunner(opts, settings, presets, tools, Reporter(console), cancel)
    try:
        summary = runner.run()
    except KeyboardInterrupt:
        console(LogEvent(WARNING, "已停止。"))
        return 130
    except (FileNotFoundError, ValueError, RuntimeError, ConfigError) as e:
        console(LogEvent(ERROR, str(e)))
        return 2
    if summary.cancelled:
        return 130
    return 1 if any(r.status == "失败" for r in summary.results) else 0
