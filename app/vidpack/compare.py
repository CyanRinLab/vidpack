"""Comparison screenshots from the command line (see vidpack/core/compare.py).

    py -3 -m vidpack.compare ORIGINAL ENCODED --at 2:46.1 [--at 44] [--out DIR]

Without --out the pictures go to logs/compare/<encoded name>/.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .core.compare import parse_time, shots
from .core.config import ConfigError, load_settings, logs_dir
from .core.tools import ToolNotFound, find_tools


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="vidpack.compare", description="原片与压缩后同一帧的左右对比截图")
    ap.add_argument("original", type=Path)
    ap.add_argument("encoded", type=Path)
    ap.add_argument("--at", action="append", required=True, metavar="TIME",
                    help="原片里的时间点：秒数或 分:秒，例如 2:46.1；可写多次")
    ap.add_argument("--out", type=Path, help="保存的文件夹（默认 logs/compare/<输出文件名>/）")
    ap.add_argument("--settings", type=Path, help="另用一个设置文件（叠加在 settings.local.json 之上）")
    args = ap.parse_args(argv)
    try:
        settings = load_settings(args.settings)
        tools = find_tools(settings)
        times = [parse_time(t) for t in args.at]
    except (ConfigError, ToolNotFound) as e:
        ap.exit(2, f"{e}\n")
    except ValueError:
        ap.error("--at 的时间写法：秒数或 分:秒，例如 2:46.1")
    for p in (args.original, args.encoded):
        if not p.is_file():
            ap.exit(2, f"找不到文件：{p}\n")
    out = args.out or logs_dir(settings) / "compare" / args.encoded.stem
    print(f"ffmpeg : {tools.ffmpeg} ({tools.ffmpeg_version})")
    for s in shots(tools.ffmpeg, args.original, args.encoded, times, out):
        print(s.describe())
        for p in (s.full, s.crop):
            if p:
                print(f"  {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
