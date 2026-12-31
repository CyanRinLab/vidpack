"""Resume manifest: which sources are done. One JSON file per output folder, in logs/manifests/."""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple


FOLDER = "manifests"                       # in logs/
MIGRATED = "migrated"                      # in logs/manifests/: files of earlier versions, after their entries moved
MANIFEST_NAME = "vidpack_manifest.json"    # earlier versions kept it under this name in the output folder

DONE = "done"
DISCARDED_LARGER = "discarded_larger"
FAILED = "failed"
CHECK_FAILED = "check_failed"         # the output failed its check, a copy of the original is there instead


def _real(folder: Path) -> str:
    """The folder with links, mapped drives and the spelling of its name resolved."""
    return os.path.realpath(folder)


def list_name(folder: Path) -> str:
    """<folder name>_<hash of the whole path>.json: readable, and different for every folder."""
    real = _real(folder)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", os.path.basename(real) or real).strip("_. ")[:60]
    digest = hashlib.sha256(os.path.normcase(real).encode("utf-8", "surrogatepass")).hexdigest()[:12]
    return f"{name or 'folder'}_{digest}.json"


def _same_folder(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:                         # not there (any more), or not reachable
        return False


def _parse(raw: bytes) -> Optional[dict]:
    """The content of a manifest, None when it is damaged."""
    try:
        data = json.loads(raw.decode("utf-8"))
        entries = data["entries"]
        if isinstance(entries, dict) and all(isinstance(e, dict) for e in entries.values()):
            return data
    except (ValueError, KeyError, TypeError):
        pass
    return None


def _read(path: Path) -> Tuple[Optional[bytes], Optional[Dict[str, dict]]]:
    """(content, entries): (None, None) = no such file, (content, None) = damaged."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, None
    except OSError as e:                    # locked, no permission: going on would overwrite the record
        raise RuntimeError(f"无法读取完成记录 {path}：{e}")
    data = _parse(raw)
    return raw, data["entries"] if data else None


def _merge(new: Dict[str, dict], old: Dict[str, dict]) -> Dict[str, dict]:
    """All entries of both; the one finished later wins."""
    out = dict(new)
    for k, e in old.items():
        if k not in out or str(e.get("finished", "")) > str(out[k].get("finished", "")):
            out[k] = e
    return out


def _move_away(src: Path, raw: bytes, target: Path):
    """Move src (content: raw) to target, also to another drive: copy, compare, only then remove src."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, target)
    if target.read_bytes() != raw:
        raise OSError(f"备份 {target} 和原文件不一致")
    if src.read_bytes() != raw:
        raise OSError("文件刚刚被改过")
    src.unlink()


class Manifest:
    """rel source path -> size, mtime, output, status, for one output folder.

    Output names do not match source names, so "already done" is decided here,
    never by looking for a file with the same name.

    Creating one only reads. prepare() moves and renames files; a real run calls it before it starts.
    """

    def __init__(self, output_dir: Path, lists_dir: Path):
        self.folder = _real(output_dir)
        self.old_path = output_dir / MANIFEST_NAME
        self.path = self._find(lists_dir)
        self.entries: Dict[str, dict] = {}
        self.frozen = False               # a quick test: nothing is recorded
        self.migrated = ""                # where prepare() put the file of an earlier version
        self.save_error = ""              # the last save failed (entries are still kept in memory)
        self._load()
        self.known = self._raw is not None or self._old_raw is not None     # there is a record of this folder
        damaged = [str(p) for p, raw, e in ((self.path, self._raw, self._new), (self.old_path, self._old_raw, self._old))
                   if raw is not None and e is None]
        self.problem = (f"完成记录已损坏：{'、'.join(damaged)}；里面记着的文件会重新压缩。"
                        "正式压缩时会把它改名备份" if damaged else "")

    def _find(self, lists_dir: Path) -> Path:
        path = lists_dir / list_name(Path(self.folder))
        if path.exists() or not lists_dir.is_dir():
            return path
        # The same folder under another address (a server by name or by number, a share of this computer).
        # Only folders of the same name are asked for: a server that is switched off answers slowly.
        name = os.path.basename(self.folder).lower()
        for p in sorted(lists_dir.glob("*.json")):
            try:
                data = _parse(p.read_bytes())
            except OSError:
                continue
            other = data.get("folder") if data else None
            if isinstance(other, str) and os.path.basename(other).lower() == name and _same_folder(other, self.folder):
                return p
        return path

    def _load(self):
        self._raw, self._new = _read(self.path)
        self._old_raw, self._old = _read(self.old_path)
        self.entries = _merge(self._new or {}, self._old or {})

    def prepare(self) -> List[str]:
        """Before a real run: put damaged files aside and take over the file of an earlier version.
        Returns what the user has to know. Raises if a damaged file would have to be overwritten."""
        self._load()                      # it may have changed since the preview
        said: List[str] = []
        broken = self.path.with_suffix(f".broken_{datetime.now():%Y%m%d_%H%M%S}.json")
        if self._raw is not None and self._new is None:
            try:
                self.path.rename(broken)
            except OSError as e:
                raise RuntimeError(f"完成记录 {self.path} 已损坏，也无法改名备份：{e}")
            said.append(f"完成记录已损坏，已改名为 {broken}")
        if self._old_raw is None:
            return said
        try:
            if self._old is None:
                if broken.exists():
                    broken = broken.with_name(broken.name.replace(".broken_", ".broken_old_"))
                _move_away(self.old_path, self._old_raw, broken)
                return said + [f"旧的完成记录已损坏，已移到 {broken}"]
            self.save()
            now = _read(self.path)[1] or {}
            if any(now.get(k) != e for k, e in self.entries.items()):
                raise OSError("写入后条目不齐")
            digest = hashlib.sha256(self._old_raw).hexdigest()[:8]      # the same content again: the same backup
            backup = self.path.parent / MIGRATED / f"{self.path.stem}_{digest}.json"
            _move_away(self.old_path, self._old_raw, backup)
            self.migrated = str(backup)
        except (OSError, RuntimeError) as e:
            said.append(f"旧的完成记录没能移到 logs，原文件保留在 {self.old_path}，下次压缩再试：{e}")
        return said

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
        if self.frozen:
            return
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
        tmp.write_text(json.dumps({"version": 1, "folder": self.folder, "entries": self.entries},
                                  ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)
