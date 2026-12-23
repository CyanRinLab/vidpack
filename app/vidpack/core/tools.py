"""Find ffmpeg / ffprobe / exiftool.

Lookup order: path set in settings.local.json / settings.json -> bundled tools/ folder -> PATH.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, Optional

from .config import APP_DIR

EXE = ".exe" if os.name == "nt" else ""
# Hide console windows of child processes when run from a GUI later.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ToolNotFound(Exception):
    pass


@dataclass
class Tools:
    ffmpeg: str
    ffprobe: str
    exiftool: Optional[str]
    ffmpeg_version: str = ""

    def describe(self) -> str:
        lines = [f"ffmpeg   : {self.ffmpeg}  ({self.ffmpeg_version})",
                 f"ffprobe  : {self.ffprobe}",
                 f"exiftool : {self.exiftool or '未找到（将跳过元数据补写）'}"]
        return "\n".join(lines)


def _candidates(name: str, configured: str = "") -> Iterable[Path]:
    exe = name + EXE
    if configured:
        p = Path(os.path.expandvars(configured))
        yield p / exe if p.is_dir() or not p.suffix else p
    tools = APP_DIR / "tools"
    yield tools / exe
    yield tools / name / exe
    yield tools / "bin" / exe
    yield tools / "ffmpeg" / "bin" / exe


def find_tool(name: str, configured: str = "", required: bool = True) -> Optional[str]:
    for cand in _candidates(name, configured):
        if cand.is_file():
            return str(cand)
    found = shutil.which(name)
    if found:
        return found
    if required:
        raise ToolNotFound(f"找不到 {name}。请安装 FFmpeg，或在 settings.local.json 的 tools.ffmpeg_dir 里写上它的 bin 文件夹。")
    return None


class ToolTimeout(RuntimeError):
    """A tool ran longer than allowed and was killed."""

    def __init__(self, cmd, timeout):
        super().__init__(f"{Path(str(cmd[0])).stem} 超过 {timeout:g} 秒没有结束，已中止")


class Cancelled(KeyboardInterrupt):
    """A run was stopped through a cancel token (GUI Stop button); handled like Ctrl+C."""


def run(cmd, cancel=None, **kw) -> subprocess.CompletedProcess:
    """subprocess.run with UTF-8 text and no console window.
    With `cancel` (anything with a .cancelled attribute) the tool is killed within 0.2 s of it being set."""
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    kw.setdefault("encoding", "utf-8")
    kw.setdefault("errors", "replace")
    if cancel is None:
        try:
            return subprocess.run(cmd, creationflags=NO_WINDOW, **kw)
        except subprocess.TimeoutExpired as e:
            raise ToolTimeout(cmd, e.timeout) from None
    timeout = kw.pop("timeout", None)
    if kw.pop("capture_output"):
        kw["stdout"] = kw["stderr"] = subprocess.PIPE
    kw.setdefault("stdin", subprocess.DEVNULL)
    deadline = time.monotonic() + timeout if timeout else None
    with subprocess.Popen(cmd, creationflags=NO_WINDOW, **kw) as proc:
        while True:
            if cancel.cancelled:
                proc.kill()
                proc.communicate()
                raise Cancelled()
            if deadline and time.monotonic() > deadline:
                proc.kill()
                proc.communicate()
                raise ToolTimeout(cmd, timeout)
            try:
                out, err = proc.communicate(timeout=0.2)   # retrying after a timeout loses no output
                break
            except subprocess.TimeoutExpired:
                continue
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def find_tools(settings: Dict) -> Tools:
    t = settings.get("tools", {})
    ffdir = t.get("ffmpeg_dir", "")
    if ffdir and not Path(os.path.expandvars(ffdir)).is_dir():
        ffdir = ""   # configured folder is gone: fall back to tools/ and PATH
    ffmpeg = find_tool("ffmpeg", ffdir)
    ffprobe = find_tool("ffprobe", ffdir)
    exiftool = find_tool("exiftool", t.get("exiftool_path", ""), required=False)
    version = ""
    try:
        first = run([ffmpeg, "-hide_banner", "-version"]).stdout.splitlines()[0]
        m = re.search(r"ffmpeg version (\S+)", first)
        version = m.group(1) if m else first
    except (OSError, IndexError):
        pass
    return Tools(ffmpeg, ffprobe, exiftool, version)


def has_filter(ffmpeg: str, name: str) -> bool:
    out = run([ffmpeg, "-hide_banner", "-filters"]).stdout
    return re.search(rf"^\s*\S+\s+{re.escape(name)}\s", out, re.M) is not None


def has_encoder(ffmpeg: str, name: str) -> bool:
    out = run([ffmpeg, "-hide_banner", "-encoders"]).stdout
    return re.search(rf"^\s*V\S*\s+{re.escape(name)}\s", out, re.M) is not None
