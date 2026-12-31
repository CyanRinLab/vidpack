"""A short summary of the compression in the _info.json of a project folder (YYMMDD_Place_Event).

_info.json belongs to the user's naming skill. It is only changed through the script of that skill, which
queues writers and refuses damaged files. The script allows 10 values per program and replaces all of them each
time, so this is a summary of the folder; what was done to a single video is in its processing tag and logs/."""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, Optional

from .manifest import CHECK_FAILED, DONE, FAILED
from .tools import run

NAME = "_info.json"
PROGRAM = "vidpack"
TIMEOUT = 30                    # seconds; the script itself waits up to 15 for other writers
COPY = ("copy", "直接复制")      # "encoder" of entries that hold a copy of the original


def is_project(folder: Path) -> bool:
    if (folder / NAME).is_file():
        return True
    m = re.fullmatch(r"(\d{6})_[A-Za-z0-9]+_[A-Za-z0-9]+", folder.name)
    try:
        return bool(m and datetime.strptime(m[1], "%y%m%d"))
    except ValueError:
        return False


def project_of(out_dir: Path, output: str) -> Optional[Path]:
    """The project folder an output (relative to out_dir) is in; the outermost one."""
    chain = [out_dir.parent] if out_dir.name.lower() == "video" else []
    chain.append(out_dir)
    for part in PurePosixPath(output).parts[:-1]:
        chain.append(chain[-1] / part)
    return next((f for f in chain if is_project(f)), None)


def _span(values: Iterable[int]) -> str:
    lo, hi = min(values), max(values)
    return f"{lo}" if lo == hi else f"{lo}-{hi}"


def summary(entries: Iterable[Dict[str, Any]], out_dir: Path, version: str, encoder: str) -> Dict[str, Any]:
    """Over everything ever finished in the folder, not only this run. Outputs that are gone do not count.
    Empty when there is nothing to tell."""
    here = [e for e in entries if e.get("status") == FAILED
            or e.get("status") in (DONE, CHECK_FAILED) and (out_dir / e.get("output", "")).is_file()]
    if not here:
        return {}
    finished = [e for e in here if e["status"] != FAILED]
    encoded = [e for e in finished if e["status"] == DONE and e.get("encoder") not in COPY]
    size = lambda key: round(sum(e.get(key) or e.get("size", 0) for e in finished) / 2 ** 30, 2)
    data = {"updated": max(e.get("finished", "") for e in here)[:10], "version": f"v{version}", "encoder": encoder,
            "compressed": len(encoded), "copied": len(finished) - len(encoded),
            "review": sum(e["status"] != DONE or bool(e.get("eye")) for e in here),
            "size_before_gib": size("in_size"), "size_after_gib": size("out_size")}
    qs = [e["q"] for e in encoded if e.get("q") is not None]        # not in entries of earlier versions
    scores = [e["vmaf"] for e in encoded if e.get("vmaf") is not None]
    if qs:
        data["cq"] = _span(qs)
    if scores:
        data["vmaf_min"] = min(scores)
    return data


def write(script: Path, folder: Path, data: Dict[str, Any]) -> Optional[str]:
    """None, or what went wrong."""
    if not script.is_file():
        return f"找不到 {script}"
    pairs = [f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in data.items()]      # quoted text stays text
    try:
        r = run([sys.executable, "-X", "utf8", str(script), "extra", str(folder), PROGRAM, *pairs], timeout=TIMEOUT)
    except (OSError, RuntimeError) as e:
        return str(e)
    return None if r.returncode == 0 else (r.stderr.strip().splitlines() or [f"返回 {r.returncode}"])[-1]


def script_path(settings: Dict[str, Any]) -> Optional[Path]:
    """The script of the skill; None when this is turned off."""
    c = settings.get("project_info", {})
    return Path(os.path.expandvars(c["script"])).expanduser() if c.get("enabled") and c.get("script") else None
