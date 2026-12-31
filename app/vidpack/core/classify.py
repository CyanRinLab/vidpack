"""Decide what kind of footage a file is: dynamic range type and source device."""
from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .probe import MediaInfo

TYPES = ("SDR", "HDR", "HLG", "LOG")


@dataclass
class Classification:
    type: str                   # label used in the file name: SDR / HDR (PQ) / HLG / LOG; Dolby Vision: its base layer
    base: str                   # what the encoder must preserve: SDR / HDR / HLG
    device_code: str
    device_name: str            # "make model" as found, for the CSV
    chroma: str
    bit_depth: int
    notes: List[str] = field(default_factory=list)
    auto_type: str = ""         # what was detected (type_rules included); differs from type only when set by hand
    manual: bool = False        # type was chosen by hand: a label, it decides nothing about the encode
    manual_note: str = ""       # also in notes
    dolby: bool = False         # Dolby Vision

    @property
    def hdr(self) -> bool:
        """HDR of any kind, whatever the label chosen by hand says."""
        return self.dolby or self.auto_type in ("HDR", "HLG") or self.base in ("HDR", "HLG")


def device_string(info: MediaInfo) -> str:
    """Best 'make model' string we can find, plus encoder / comment hints."""
    make = info.ff_tag("com.apple.quicktime.make", "make", "make-eng") or str(info.exif_tag("Keys:Make", "Make") or "")
    model = info.ff_tag("com.apple.quicktime.model", "model", "model-eng") or str(info.exif_tag("Keys:Model", "Model") or "")
    if model.lower().startswith(make.lower()):
        make = ""   # "Canon" + "Canon EOS R6m2"
    parts = [make, model]
    # Hints for cameras that store no make/model (DJI writes "encoder", Fujifilm a comment)
    if not make and not model:
        parts += [info.ff_tag("encoder", "comment", "com.apple.quicktime.software"),
                  str(info.exif_tag("Encoder", "Information") or "")]
    seen, out = set(), []
    for p in (x.strip() for x in parts if x and x.strip()):
        if p.lower().startswith(("lavf", "lavc")):   # written by FFmpeg itself, says nothing about the camera
            continue
        if p.lower() not in seen:
            seen.add(p.lower())
            out.append(p)
    return " ".join(out)


def device_code(info: MediaInfo, settings: Dict) -> (str, str):
    name = device_string(info)
    low = name.lower()
    naming = settings.get("naming", {})
    for d in settings.get("devices", []):
        m = d.get("match")
        if m and m.lower() in low:
            return d["code"], name
    for make, code in settings.get("make_fallback", {}).items():
        if make.startswith("_"):
            continue
        if re.search(rf"\b{re.escape(make.lower())}\b", low):
            return code, name
    if name:
        return naming.get("unknown_camera", "CAM"), name
    return naming.get("unknown_source", "UNK"), ""


def _is_log(info: MediaInfo, settings: Dict) -> Optional[str]:
    for rule in settings.get("log_detection", []):
        tag = rule.get("tag")
        if not tag:
            continue
        val = info.exif_tag(tag)
        if val in (None, ""):
            continue
        sval = str(val).strip().lower()
        if "values" in rule and sval in {str(x).lower() for x in rule["values"]}:
            return f"{tag} = {val}"
        if "not" in rule and sval not in {str(x).lower() for x in rule["not"]}:
            return f"{tag} = {val}"
    return None


def _forced_type(rel_path: str, settings: Dict) -> Optional[str]:
    rel = rel_path.replace("\\", "/")
    for rule in settings.get("type_rules", []):
        pat, typ = rule.get("pattern"), rule.get("type")
        if pat and typ and fnmatch.fnmatch(rel.lower(), pat.lower()):
            return typ.upper()
    return None


def classify(info: MediaInfo, settings: Dict, rel_path: str = "", force_type: Optional[str] = None) -> Classification:
    notes: List[str] = []
    trc = info.transfer
    if trc == "smpte2084":
        base = "HDR"
    elif trc == "arib-std-b67":
        base = "HLG"
    else:
        base = "SDR"

    dovi = info.dovi
    if dovi:
        compat = str(dovi.get("dv_bl_signal_compatibility_id", ""))
        # 1 = HDR10 base, 2 = SDR base, 4 = HLG base (iPhone profile 8.4)
        if base == "SDR":
            base = {"1": "HDR", "4": "HLG"}.get(compat, base)
        notes.append(f"杜比视界 Profile {dovi.get('dv_profile', '?')}.{compat or '?'}，基础层 {base}")
        typ = "HDR" if base == "SDR" and compat != "2" else base     # profile 5 has no SDR or HDR10 base layer
    else:
        typ = base

    if typ == "SDR" and not dovi:
        why = _is_log(info, settings)
        if why:
            typ = "LOG"
            notes.append(f"识别为 Log 素材（{why}）")

    forced = _forced_type(rel_path, settings)
    if forced:
        if forced not in TYPES:
            notes.append(f"忽略未知类型 {forced}")
        elif forced != typ:
            notes.append(f"类型按规则指定为 {forced}（检测结果 {typ}）")
            typ = forced

    auto_type, manual, manual_note = typ, bool(force_type) and force_type != "auto", ""
    if manual:
        if force_type not in TYPES:
            raise ValueError(f"素材类型只能是 auto / {' / '.join(TYPES)}，现在是 {force_type}")
        typ = force_type
        if typ != auto_type:
            manual_note = f"手动指定 {typ}，自动识别为 {auto_type}"
            notes.append(manual_note)

    code, name = device_code(info, settings)
    return Classification(typ, base, code, name, info.chroma, info.bit_depth, notes,
                          auto_type, manual, manual_note, bool(dovi))
