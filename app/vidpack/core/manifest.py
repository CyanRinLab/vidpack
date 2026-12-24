"""Resume manifest (which sources are done) and the per-run CSV report."""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, Optional


MANIFEST_NAME = "vidpack_manifest.json"

DONE = "done"
DISCARDED_LARGER = "discarded_larger"
FAILED = "failed"
CHECK_FAILED = "check_failed"         # the output failed its check, a copy of the original is there instead


class Manifest:
    """JSON file in the output root: rel source path -> size, mtime, output, status.

    Output names no longer match source names, so "already done" is decided here,
    never by looking for a file with the same name.
    """

    def __init__(self, output_dir: Path):
        self.path = output_dir / MANIFEST_NAME
        self.entries: Dict[str, dict] = {}
        self.problem = ""                 # the file was damaged: what happened to it
        self.save_error = ""              # the last save failed (entries are still kept in memory)
        if self.path.exists():
            try:
                raw = self.path.read_bytes()
            except OSError as e:          # locked, no permission: going on would overwrite the record
                raise RuntimeError(f"无法读取完成记录 {self.path}：{e}")
            try:
                entries = json.loads(raw.decode("utf-8"))["entries"]
                if not isinstance(entries, dict) or not all(isinstance(e, dict) for e in entries.values()):
                    raise ValueError("entries")
                self.entries = entries
            except (ValueError, KeyError, TypeError):
                # Keep the damaged file under another name instead of silently losing history
                backup = self.path.with_suffix(f".broken_{datetime.now():%Y%m%d_%H%M%S}.json")
                try:
                    self.path.replace(backup)
                except OSError as e:
                    raise RuntimeError(f"完成记录 {self.path} 已损坏，也无法改名备份：{e}")
                self.problem = f"完成记录已损坏，已改名为 {backup.name}；之前压完的文件会重新压缩"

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
        if e.get("status") in (DONE, CHECK_FAILED):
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
        try:
            self.save()
            self.save_error = ""
        except OSError as e:              # locked by another program: the next save writes this entry too
            self.save_error = str(e)

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": 1, "entries": self.entries}, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(tmp, self.path)
