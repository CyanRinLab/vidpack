"""When may an earlier prediction be used again? Same file, same settings, same FFmpeg.

The file fingerprint and the settings hash below, plus the FFmpeg version, are stored with every
prediction (logs/vidpack_history.sqlite); all three must match.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

EDGE_BYTES = 1 << 20          # hashed at each end of the file
SEARCH_VERSION = 3            # raise when the search itself changes (sample choice, pass rule ...)

# Keys of BatchRunner.auto_cfg that decide which CQ comes out. Not in the hash on purpose:
#   min_seconds   decides whether a file is searched at all, before any prediction is looked up
#   eye_below     only marks files for a look
AUTO_KEYS = ("cq_mode", "manual_cq", "lo", "hi", "target_mean", "target_p5", "pct", "seg", "scale", "model",
             "full_check", "full_min", "low_vmaf", "low_share", "low_window", "max_down")


def fingerprint(path: Path, size: int, mtime_ns: int) -> Optional[str]:
    """SHA-256 over size + modification time + the first and last 1 MiB. None if unreadable."""
    h = hashlib.sha256(f"{size}|{mtime_ns}|".encode())
    try:
        with open(path, "rb") as fh:
            h.update(fh.read(EDGE_BYTES))
            fh.seek(max(0, size - EDGE_BYTES))
            h.update(fh.read(EDGE_BYTES))
    except OSError:
        return None
    return h.hexdigest()


def settings_hash(preset_key: str, v_template: List[Any], gop_seconds: float, filters: Optional[str],
                  auto_cfg: Dict[str, Any]) -> str:
    """Hash of everything that influences the CQ choice, and nothing else (no folders, no handling of
    larger / efficient files, no naming, no display settings)."""
    data = {"search": SEARCH_VERSION, "preset": preset_key, "args": [str(a) for a in v_template],
            "gop_seconds": gop_seconds, "filters": filters or "",
            "auto": {k: auto_cfg.get(k) for k in AUTO_KEYS}}
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
