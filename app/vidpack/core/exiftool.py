"""Thin ExifTool wrapper.

Arguments go through a UTF-8 argument file (-@) with -charset filename=utf8 so that
paths with spaces, Chinese or Japanese characters work on Windows.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .tools import run


CONFIG = Path(__file__).with_name("exiftool_vidpack.config")


class ExifTool:
    def __init__(self, exe: Optional[str]):
        self.exe = exe

    @property
    def available(self) -> bool:
        return bool(self.exe)

    def execute(self, args: Sequence[str], timeout: Optional[float] = None,
                own_keys: bool = False) -> Tuple[int, str, str]:
        """Run exiftool with args (one per line in an argfile). Returns (code, stdout, stderr).
        own_keys: also know vidpack's own key. The files in args must then be absolute paths."""
        if not self.exe:
            return 127, "", "exiftool not available"
        fd, argfile = tempfile.mkstemp(prefix="vidpack_exif_", suffix=".args")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                for a in ["-charset", "filename=utf8", "-api", "LargeFileSupport=1", *args]:
                    if "\n" in a:
                        raise ValueError("exiftool argument contains a newline")
                    fh.write(a + "\n")
            kw = {"timeout": timeout}
            cmd = [self.exe]
            if own_keys:       # must be the first argument; by its bare name, so that no path is on the command line
                cmd += ["-config", CONFIG.name]
                kw["cwd"] = str(CONFIG.parent)
            r = run([*cmd, "-@", argfile], **kw)
            return r.returncode, r.stdout, r.stderr
        finally:
            try:
                os.unlink(argfile)
            except OSError:
                pass

    def read(self, path: Path, tags: Sequence[str] = ()) -> Dict[str, object]:
        """All tags (or the given ones) as {"Group1:Name": value}. Empty dict on failure."""
        if not self.exe:
            return {}
        code, out, _ = self.execute(["-j", "-G1", "-struct", *[f"-{t}" for t in tags], str(path)])
        if not out.strip():
            return {}
        try:
            data: List[dict] = json.loads(out)
        except json.JSONDecodeError:
            return {}
        return data[0] if data else {}
