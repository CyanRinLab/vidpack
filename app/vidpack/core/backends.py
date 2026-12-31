"""Encoder backends. Each one maps a codec to an FFmpeg encoder and knows how to check
that it really works on this machine.

Today: NVIDIA NVENC (gpu) and software (cpu). Intel QSV / AMD AMF / Apple VideoToolbox
slot in as extra GPU backends later: add a class, a preset ("hevc-qsv" ...) in
presets.json, and append it to GPU_BACKENDS.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from .tools import Tools, has_encoder, run


class Backend:
    key = ""                  # preset suffix in presets.json: "<codec>-<key>"
    label = ""
    encoders: Dict[str, str] = {}

    def encoder(self, codec: str) -> Optional[str]:
        return self.encoders.get(codec)

    def check(self, tools: Tools, codec: str) -> Optional[str]:
        """None if usable, otherwise the reason it is not."""
        raise NotImplementedError


def test_encode(tools: Tools, encoder: str, extra: List[str] = ()) -> Optional[str]:
    """1-second 10-bit test encode. Listing in `ffmpeg -encoders` is not enough:
    the encoder may be compiled in while the GPU / driver cannot run it."""
    cmd = [tools.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
           "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30:d=1",
           "-pix_fmt", "p010le", "-c:v", encoder, *extra, "-f", "null", "-"]
    try:
        r = run(cmd, timeout=60)
    except Exception as e:   # timeout, missing binary
        return str(e)
    if r.returncode != 0:
        for line in (r.stderr or "").strip().splitlines():
            line = re.sub(r"^(\[[^\]]*\]\s*)+", "", line).strip()   # drop "[enc @ 0x..]" prefixes
            if line:
                return line                                          # first line holds the cause
        return f"exit code {r.returncode}"
    return None


class NvencBackend(Backend):
    key = "gpu"
    label = "NVIDIA NVENC"
    encoders = {"hevc": "hevc_nvenc", "av1": "av1_nvenc"}

    def check(self, tools: Tools, codec: str) -> Optional[str]:
        enc = self.encoder(codec)
        if not enc:
            return f"NVENC 不支持 {codec}"
        if not has_encoder(tools.ffmpeg, enc):
            return f"这个 FFmpeg 没有编译 {enc}"
        extra = ["-profile:v", "main10"] if codec == "hevc" else []
        err = test_encode(tools, enc, extra)
        if err and codec == "av1":
            return f"测试编码失败（AV1 硬件编码需要 RTX 40 系或更新的显卡）：{err}"
        return f"测试编码失败：{err}" if err else None


class CpuBackend(Backend):
    key = "cpu"
    label = "CPU"
    encoders = {"hevc": "libx265", "av1": "libsvtav1"}

    def check(self, tools: Tools, codec: str) -> Optional[str]:
        enc = self.encoder(codec)
        if not enc or not has_encoder(tools.ffmpeg, enc):
            return f"这个 FFmpeg 没有编译 {enc}"
        return None


# Order = preference within the gpu mode. Future: QsvBackend(), AmfBackend(), VideoToolboxBackend()
GPU_BACKENDS: List[Backend] = [NvencBackend()]
CPU_BACKEND = CpuBackend()

_cache: Dict[Tuple[str, str, str], Optional[str]] = {}


def select_backend(mode: str, codec: str, tools: Tools, presets: Dict, warn=None) -> Tuple[Backend, str]:
    """Pick a working backend. gpu mode falls back to cpu (with a warning) when no GPU encoder works."""
    warn = warn or (lambda msg: None)
    if mode == "gpu":
        reasons = []
        for b in GPU_BACKENDS:
            key = f"{codec}-{b.key}"
            if key not in presets["presets"]:
                reasons.append(f"{b.label}: presets.json 里没有 {key}")
                continue
            ck = (tools.ffmpeg, b.key, codec)
            if ck not in _cache:
                _cache[ck] = b.check(tools, codec)
            if _cache[ck] is None:
                return b, key
            reasons.append(f"{b.label}: {_cache[ck]}")
        warn("没有可用的 GPU 编码器，改用 CPU（速度会慢很多）。原因：" + "；".join(reasons))
    err = CPU_BACKEND.check(tools, codec)
    if err:
        raise RuntimeError(err)
    return CPU_BACKEND, f"{codec}-cpu"


# ---------------------------------------------------------------------- adaptive quantisation (AQ)
# GPU: "off / on"  -> NVENC -spatial-aq 1 -temporal-aq 1
# CPU: "default / strong" -> x265 and SVT-AV1 already use AQ by default (aq-mode=2);
#      strong = x265 aq-mode=3 (extra bias for dark scenes), SVT-AV1 enable-variance-boost=1
NVENC_AQ = ["-spatial-aq", "1", "-temporal-aq", "1"]
CPU_AQ = {"libx265": ("-x265-params", "aq-mode=3"), "libsvtav1": ("-svtav1-params", "enable-variance-boost=1")}
_aq_cache: Dict[Tuple[str, str, str], Tuple[List[str], str]] = {}


def _encoder_of(args: List[str]) -> str:
    return args[args.index("-c:v") + 1] if "-c:v" in args else ""


def _append_param(args: List[str], flag: str, extra: str) -> List[str]:
    out = list(args)
    if flag in out:
        i = out.index(flag) + 1
        out[i] = f"{out[i]}:{extra}" if out[i] else extra
    else:
        out += [flag, extra]
    return out


def _param_rejected(tools: Tools, args: List[str]) -> Optional[str]:
    """Run a tiny encode with `args`; x265 / SVT-AV1 only *warn* about unknown keys, so read stderr."""
    cmd = [tools.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "warning",
           "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=0.5", *args, "-f", "null", "-"]
    try:
        r = run(cmd, timeout=120)
    except Exception as e:
        return str(e)
    if r.returncode != 0:
        return (r.stderr or "").strip().splitlines()[-1] if (r.stderr or "").strip() else f"exit {r.returncode}"
    for line in (r.stderr or "").splitlines():
        if re.search(r"Error parsing option|Unknown option|invalid option", line, re.I):
            return re.sub(r"^(\[[^\]]*\]\s*)+", "", line).strip()
    return None


def apply_aq(tools: Tools, args: List[str]) -> Tuple[List[str], str]:
    """Encoder args with AQ on / strong, checked on this machine once.
    Returns (args, warning): warning is "" when everything requested is in effect."""
    enc = _encoder_of(args)
    key = (tools.ffmpeg, enc, " ".join(args))
    if key in _aq_cache:
        return _aq_cache[key]
    probe_args = [str(a).format(q=30, gop=60) for a in args]
    if enc.endswith("_nvenc"):
        res = (list(args) + NVENC_AQ, "")
        err = test_encode(tools, enc, _strip_codec(probe_args) + NVENC_AQ)
        if err:
            err2 = test_encode(tools, enc, _strip_codec(probe_args) + NVENC_AQ[:2])
            res = (list(args) + NVENC_AQ[:2], f"显卡不支持 temporal AQ，只开 spatial AQ（{err}）") if not err2 \
                else (list(args), f"显卡不支持 AQ，已去掉（{err}）")
    elif enc in CPU_AQ:
        flag, extra = CPU_AQ[enc]
        new = _append_param(args, flag, extra)
        err = _param_rejected(tools, _append_param(probe_args, flag, extra))
        res = (new, "") if not err else (list(args), f"这个 FFmpeg 的 {enc} 不支持 {extra}，已去掉（{err}）")
    else:
        res = (list(args), f"{enc or '这个编码器'} 没有可用的 AQ 设置")
    _aq_cache[key] = res
    return res


# ---------------------------------------------------------------------- chroma subsampling
# 10-bit input formats. An encoder that is not listed for a chroma cannot do it. SVT-AV1 must be refused
# here: asked for 4:2:2 it makes a 4:2:0 file and reports success.
PIX_FMTS = {
    "hevc_nvenc": {"420": "p010le", "422": "p210le", "444": "yuv444p16le"},
    "av1_nvenc": {"420": "p010le"},
    "libx265": {"420": "yuv420p10le", "422": "yuv422p10le", "444": "yuv444p10le"},
    "libsvtav1": {"420": "yuv420p10le"},
}
CHROMAS = ("420", "422", "444")           # from less to more colour detail
_chroma_cache: Dict[Tuple[str, str, str], Optional[str]] = {}


def used_chroma(wanted: str, source: str) -> str:
    """The chosen chroma, but never more than the original has (anything unusual counts as 4:2:0)."""
    have = source if source in CHROMAS else "420"
    return min(wanted, have, key=CHROMAS.index)


def chroma_args(args: List[str], chroma: str) -> List[str]:
    """Encoder args for this chroma. 4:2:0 is what the presets say: unchanged."""
    if chroma == "420":
        return args
    out = list(args)
    out[out.index("-pix_fmt") + 1] = PIX_FMTS[_encoder_of(args)][chroma]
    return out


def chroma_problem(tools: Tools, args: List[str], chroma: str) -> Optional[str]:
    """Why these encoder args cannot make this chroma on this computer, or None. Tried once."""
    if chroma == "420":
        return None
    enc = _encoder_of(args)
    name = ":".join(chroma)
    if chroma not in PIX_FMTS.get(enc, {}) or "-pix_fmt" not in args:
        return f"{enc} 只支持 4:2:0，不能输出 {name}。请把色度抽样改回 4:2:0，或改用 HEVC"
    key = (tools.ffmpeg, enc, chroma)
    if key not in _chroma_cache:
        probe = [str(a).format(q=30, gop=60) for a in args]
        err = test_encode(tools, enc, _strip_codec(probe) + ["-pix_fmt", PIX_FMTS[enc][chroma]])
        _chroma_cache[key] = f"{enc} 在这台电脑上不能输出 {name}（{err}）。请把色度抽样改回 4:2:0，或改用 CPU" if err else None
    return _chroma_cache[key]


# ---------------------------------------------------------------------- legal CQ / CRF values
# 0 is left out where it does not mean "best": NVENC takes it as automatic, SVT-AV1 as its default.
LEGAL_Q = {"hevc_nvenc": (1, 51), "av1_nvenc": (1, 63), "libx265": (0, 51), "libsvtav1": (1, 63)}


def legal_q(args: List[str]) -> Tuple[int, int]:
    return LEGAL_Q.get(_encoder_of(args), (1, 51))


def _strip_codec(args: List[str]) -> List[str]:
    """Drop '-c:v X' (test_encode adds it) and the 4:2:0 pix_fmt (test_encode sets p010le)."""
    out, skip = [], 0
    for i, a in enumerate(args):
        if skip:
            skip -= 1
            continue
        if a in ("-c:v", "-pix_fmt"):
            skip = 1
            continue
        out.append(a)
    return out
