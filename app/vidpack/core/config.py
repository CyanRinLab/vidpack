"""Load presets.json (encoding parameters) and settings.json (everything else)."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional


def app_dir() -> Path:
    """Folder that holds presets.json, settings.json and the bundled tools/ folder."""
    if getattr(sys, "frozen", False):          # packaged build (later)
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


APP_DIR = app_dir()


def project_dir() -> Path:
    """Folder the user works in (holds input/, output/ and vidpack.cmd).
    The code lives in its app/ subfolder."""
    return APP_DIR.parent if APP_DIR.name.lower() == "app" else APP_DIR


PROJECT_DIR = project_dir()

# Used when settings.json is missing a key, so an older settings file keeps working.
DEFAULT_SETTINGS: Dict[str, Any] = {
    "tools": {"ffmpeg_dir": "", "exiftool_path": ""},
    "paths": {"default_input": "input", "default_output": "output"},
    "output": {"folder_suffix": "_vidpack", "container": "mp4"},
    "naming": {
        "template": "{date}_{time}_{src}_{type}_{ori}_{size}_{cmp}",
        "date_format": "%y%m%d",
        "time_format": "%H%M%S",
        "omit_sdr": False,
        "unknown_camera": "UNK",
        "unknown_source": "UNK",
        "square": "",
        "test_suffix": "_test{n}s",
    },
    "devices": [],
    "make_fallback": {},
    "creation_time_is_local": {"codes": []},
    "log_detection": [],
    "type_rules": [],
    "audio": {"skip_codecs": ["apac"]},
    "metadata": {"exiftool_copy": True, "map_to_xmp": True, "ffmpeg_metadata_tags": "auto"},
    "project_info": {"enabled": False, "script": ""},
    "logs": {"dir": "logs"},
    "skip_efficient": {"enabled": True, "hevc_bpp": 0.05, "av1_bpp": 0.04},
    "auto_cq": {"target_mean": 93.0, "target_p5": 90.0, "low_percentile": 5, "min_duration_seconds": 0,
                "range_below": 5, "range_above": 7, "segment_seconds": 4,
                "vmaf_scale_height": 1080, "vmaf_model": "vmaf_v0.6.1",
                "eye_check_below": 85.0, "full_check_min_seconds": 0, "low_frame_vmaf": 87.0,
                "low_frame_share": 0.3, "low_frame_window_seconds": 1.0, "max_step_down": 2},
}


class ConfigError(Exception):
    pass


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if k.startswith("_"):
            continue
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise ConfigError(f"找不到配置文件：{path}")
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path.name} 格式错误（第 {e.lineno} 行）：{e.msg}")
    except UnicodeDecodeError:
        raise ConfigError(f"{path.name} 不是 UTF-8 编码，请用 UTF-8 重新保存")
    except OSError as e:
        raise ConfigError(f"无法读取 {path.name}：{e}")
    if not isinstance(data, dict):
        raise ConfigError(f"{path.name} 格式错误：最外层应该是 {{ }}")
    return data


def load_presets(path: Optional[Path] = None) -> Dict[str, Any]:
    path = path or APP_DIR / "presets.json"
    data = _read_json(path)
    if "presets" not in data:
        raise ConfigError(f"{path.name} 里没有 \"presets\"")
    for key, p in data["presets"].items():
        for field in ("label", "quality", "args"):
            if field not in p:
                raise ConfigError(f"{path.name} 的预设 {key} 缺少 \"{field}\"")
    data.setdefault("gop_seconds", 2)
    data.setdefault("audio", {"copy_codecs": [], "fallback_codec": "aac", "fallback_bitrate": "320k"})
    return data


LOCAL_NAME = "settings.local.json"


def load_settings(path: Optional[Path] = None, base_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Defaults <- settings.json (shared) <- settings.local.json (this computer only, not in git)
    <- `path` (--settings), if given. Both base files are in `base_dir` (default: the app folder).

    The local file only needs the keys it changes, e.g. {"tools": {"ffmpeg_dir": "C:/ffmpeg/bin"}}.
    A --settings file is read last and may also hold only the keys it changes, so this computer's
    settings (FFmpeg path and so on) still apply under it.
    """
    shared = Path(base_dir or APP_DIR) / "settings.json"
    data = copy.deepcopy(DEFAULT_SETTINGS)
    for f in (shared, shared.with_name(LOCAL_NAME)):
        if f.exists():
            data = _deep_merge(data, _migrate(_read_json(f)))
    if path is not None and Path(path).resolve() not in (shared.resolve(), shared.with_name(LOCAL_NAME).resolve()):
        if not Path(path).exists():
            raise ConfigError(f"找不到设置文件：{path}")
        data = _deep_merge(data, _migrate(_read_json(Path(path))))
    return data


def _migrate(d: Dict[str, Any]) -> Dict[str, Any]:
    """Renamed keys in older settings files."""
    ac = d.get("auto_cq")
    if isinstance(ac, dict) and "target_low" in ac and "target_p5" not in ac:
        ac["target_p5"] = ac.pop("target_low")
    return d


def update_local_settings(patch: Dict[str, Any], path: Optional[Path] = None) -> Path:
    """Merge `patch` into settings.local.json (created if missing), keeping every other key."""
    local = (path or APP_DIR / "settings.json").with_name(LOCAL_NAME)
    data = _read_json(local) if local.exists() else {}
    data = _deep_merge(data, patch)
    tmp = local.with_name(local.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(local)
    return local


def logs_dir(settings: Dict[str, Any]) -> Path:
    """Central history folder (relative = project folder)."""
    q = Path(settings.get("logs", {}).get("dir", "logs"))
    return q if q.is_absolute() else PROJECT_DIR / q


def default_paths(settings: Dict[str, Any]) -> "tuple[Path, Path]":
    """input/ and output/ used when no folder is given (relative paths = project folder)."""
    p = settings.get("paths", {})
    def resolve(v: str) -> Path:
        q = Path(v)
        return q if q.is_absolute() else PROJECT_DIR / q
    return resolve(p.get("default_input", "input")), resolve(p.get("default_output", "output"))
