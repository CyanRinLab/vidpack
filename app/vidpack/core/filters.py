"""Pluggable video filter chain.

Empty by default: the pixel-format conversion (to 10-bit, 4:2:0 by default) is done by the
-pix_fmt in presets.json. Steps added here run before that conversion, e.g. a
batch .cube LUT later:  FilterChain([Lut3D("look.cube")])
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from .classify import Classification
from .probe import MediaInfo


def escape_filter_path(path: Path) -> str:
    """Quote a file path for use inside an FFmpeg filter argument (Windows-safe)."""
    p = str(Path(path).resolve()).replace("\\", "/")
    return "'" + p.replace("'", r"'\''").replace(":", r"\:") + "'"


class FilterStep:
    name = "filter"

    def build(self, info: MediaInfo, cls: Classification) -> Optional[str]:
        """Filter expression for this file, or None to skip."""
        raise NotImplementedError


class Lut3D(FilterStep):
    """Apply a 3D LUT (.cube). Not used by the CLI yet; here so the chain is ready for it."""
    name = "lut3d"

    def __init__(self, cube: Path, interp: str = "tetrahedral", only_types: Optional[List[str]] = None):
        self.cube = Path(cube)
        self.interp = interp
        self.only_types = only_types     # e.g. ["LOG"] to apply only to log footage

    def build(self, info, cls):
        if self.only_types and cls.type not in self.only_types:
            return None
        return f"lut3d=file={escape_filter_path(self.cube)}:interp={self.interp}"


class FilterChain:
    def __init__(self, steps: Optional[List[FilterStep]] = None):
        self.steps: List[FilterStep] = list(steps or [])

    def add(self, step: FilterStep):
        self.steps.append(step)

    def build(self, info: MediaInfo, cls: Classification) -> Optional[str]:
        parts = [s for s in (step.build(info, cls) for step in self.steps) if s]
        return ",".join(parts) or None
