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
