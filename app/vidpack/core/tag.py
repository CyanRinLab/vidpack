"""The processing tag: one line in the finished file that says how vidpack made it.

QuickTime key "vidpack" (ffprobe: com.apple.quicktime.vidpack, ExifTool: Keys:Vidpack), "key=value"
separated by semicolons. The history record of the file has the same id.
Never put in: user or computer name, paths, the name of the original, a time of day.
"""
from __future__ import annotations

import re
import subprocess
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Dict, Optional

from .. import __version__
from .config import APP_DIR
from .tools import run

KEYS = ("com.apple.quicktime.vidpack", "vidpack")      # as ffprobe names it, with and without the prefix


@lru_cache(maxsize=None)
def version() -> str:
    """0.1.0+<short git commit>, with -dirty for uncommitted changes. Only the number without git."""
    if (APP_DIR.parent / ".git").exists():
        try:
            r = run(["git", "--no-optional-locks", "describe", "--always", "--dirty", "--exclude=*"],
                    cwd=str(APP_DIR), timeout=10)
            if r.returncode == 0 and re.fullmatch(r"[0-9a-f]+(-dirty)?", r.stdout.strip()):
                return f"{__version__}+{r.stdout.strip()}"
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass
    return __version__


def new_id() -> str:
    """Random, so it says nothing about the file or the computer."""
    return uuid.uuid4().hex[:16]


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def build(**fields: Any) -> str:
    """Fields that are None are left out."""
    return ";".join(f"{k}={re.sub(r'[;=]|[^ -~]', '_', str(v))}" for k, v in fields.items() if v is not None)


def parse(text: str) -> Dict[str, str]:
    return dict(p.split("=", 1) for p in text.split(";") if "=" in p)


def read(format_tags: Dict[str, str]) -> Optional[str]:
    """The tag of a file, from what ffprobe shows."""
    return next((format_tags[k] for k in KEYS if format_tags.get(k)), None)
