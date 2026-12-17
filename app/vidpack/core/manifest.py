"""Resume manifest (which sources are done) and the per-run CSV report."""
from __future__ import annotations

import csv
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, Optional

from .events import FileResult

MANIFEST_NAME = "vidpack_manifest.json"

DONE = "done"
DISCARDED_LARGER = "discarded_larger"
FAILED = "failed"


class Manifest:
    """JSON file in the output root: rel source path -> size, mtime, output, status.

    Output names no longer match source names, so "already done" is decided here,
    never by looking for a file with the same name.
    """

    def __init__(self, output_dir: Path):
        self.path = output_dir / MANIFEST_NAME
        self.entries: Dict[str, dict] = {}
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                self.entries = data.get("entries", {})
            except (OSError, json.JSONDecodeError):
                # Keep a copy of the unreadable file instead of silently losing history
                backup = self.path.with_suffix(f".broken_{datetime.now():%Y%m%d_%H%M%S}.json")
                try:
                    self.path.replace(backup)
                except OSError:
                    pass

    @staticmethod
    def key(rel_source: str) -> str:
        return rel_source.replace("\\", "/")

    def get(self, rel_source: str) -> Optional[dict]:
        return self.entries.get(self.key(rel_source))

    def is_done(self, rel_source: str, size: int, mtime_ns: int, output_dir: Path,
                settings_key: str = "", redo_changed: bool = False) -> Optional[dict]:
        """The entry if this exact source file (same size + mtime) was finished before."""
        e = self.get(rel_source)
        if not e or e.get("size") != size or e.get("mtime_ns") != mtime_ns:
            return None
        if e.get("status") == DONE:
            if not (output_dir / e.get("output", "")).is_file():
                return None          # output was deleted by the user -> encode again
        elif e.get("status") != DISCARDED_LARGER:
            return None
        if redo_changed and settings_key and e.get("settings") != settings_key:
            return None
        return e

    def reserved_outputs(self) -> Iterable[str]:
        """Output paths (relative, lower-case) owned by finished entries."""
        for e in self.entries.values():
            if e.get("output") and e.get("status") in (DONE, DISCARDED_LARGER):
                yield e["output"].replace("\\", "/").lower()

    def totals(self, output_dir: Path) -> "tuple[int, int, int]":
        """(files, source bytes, output bytes) over finished outputs that still exist."""
        n = tin = tout = 0
        for e in self.entries.values():
            if e.get("status") == DONE and e.get("in_size") and e.get("out_size") \
                    and (output_dir / e.get("output", "")).is_file():
                n += 1
                tin += e["in_size"]
                tout += e["out_size"]
        return n, tin, tout

    def record(self, rel_source: str, size: int, mtime_ns: int, output_rel: str, status: str,
               settings_key: str, extra: Optional[dict] = None):
        entry = {
            "size": size,
            "mtime_ns": mtime_ns,
            "output": output_rel.replace("\\", "/"),
            "status": status,
            "settings": settings_key,
            "finished": datetime.now().isoformat(timespec="seconds"),
        }
        if extra:
            entry.update(extra)
        self.entries[self.key(rel_source)] = entry
        self.save()

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": 1, "entries": self.entries}, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(tmp, self.path)


CSV_HEADER = ["原路径", "新文件名", "来源设备", "HDR类型", "编码器", "原大小(MB)", "新大小(MB)",
              "压缩率", "耗时(秒)", "状态", "备注"]


def _mb(n: int) -> str:
    return f"{n / 2**20:.1f}" if n else ""


def write_report(path: Path, results: Iterable[FileResult]):
    """UTF-8 with BOM so Excel opens Chinese headers correctly."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(CSV_HEADER)
        for r in results:
            w.writerow([
                str(r.source), r.out_name, r.device, r.hdr_type, r.encoder,
                _mb(r.in_size), _mb(r.out_size),
                f"{r.ratio:.1%}" if r.ratio else "",
                f"{r.seconds:.1f}" if r.seconds else "",
                r.status, "；".join(r.notes),
            ])
