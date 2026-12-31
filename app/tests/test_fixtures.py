"""Every made-up clip of tests/fixtures through the complete compression, on the GPU and on the CPU.
Run: py -3 -m unittest discover tests"""
import shutil
import tempfile
import unittest
from pathlib import Path

import test_ffmpeg
import test_safety
from fixtures import clips
from vidpack.core import backends
from vidpack.core.config import load_presets
from vidpack.core.probe import first_video_stream, ffprobe_json

TOOLS = test_ffmpeg.TOOLS
# Automatic CQ search: these cover the reuse of the whole-file trial as the output video
AUTO = ("portrait.mp4", "vfr.mp4", "late_audio.mp4", "subtitles.mkv", "short.mp4", "cut_off.mp4")
STATUS = {"ok": ("成功", "比原文件大"), "copied": ("成功",), "check": ("成品检查失败",), "damaged": ("失败",)}


@unittest.skipUnless(test_ffmpeg.READY, "needs FFmpeg with libx264, libx265 and libvmaf")
class TestClipsOnCpu(test_safety.Real):
    mode = "cpu"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.box = Path(tempfile.mkdtemp(prefix="vidpack_clips_"))
        cls.addClassCleanup(shutil.rmtree, cls.box, ignore_errors=True)
        cls.want = clips.make_all(TOOLS.ffmpeg, cls.box)

    def use(self, names):
        for name in names:
            shutil.copyfile(self.box / name, self.src / name)
        self.protect()
        return {n: self.want[n] for n in names}

    def streams(self, path):
        return ffprobe_json(TOOLS.ffprobe, path)["streams"]

    def test_preset(self):
        self.run_all(self.use(self.want), auto_cq=False)

    def test_automatic_cq(self):
        got = self.run_all(self.use(AUTO), auto_cq=True)
        for name in ("portrait.mp4", "vfr.mp4", "late_audio.mp4", "short.mp4"):
            self.assertIn("整片试编码", got[name].q_note)

    def run_all(self, wanted, **kw):
        s = self.compress(mode=self.mode, larger="keep", **kw)
        got = {r.rel_source: r for r in s.results}
        self.assertEqual(set(got), set(wanted))
        for name, want in wanted.items():
            with self.subTest(name):
                self.check(name, want, got[name])
        files = {p.name for p in self.out.iterdir()}
        self.assertEqual(files, {r.out_name for n, r in got.items() if wanted[n] != "damaged"})
        self.assertEqual(sum("成品检查：通过" in e.message for e in self.log), list(wanted.values()).count("ok"))
        self.assert_untouched()
        return got

    def check(self, name, want, r):
        self.assertIn(r.status, STATUS[want], r.notes)
        notes = " ".join(r.notes)
        if want == "damaged":
            self.assertIn("原片损坏", notes)
            return
        if want in ("check", "copied"):
            self.assertEqual(test_safety.sha(r.output), self.before[self.src / name])
            self.assertRegex(notes, {"odd_size.mp4": "317x179", "data_camm.mp4": "camm", "two_videos.mp4": "第二条"}[name])
            return
        # measured here once more, independently of vidpack/verify.py
        src, out = self.streams(self.src / name), self.streams(r.output)
        a, b = first_video_stream(src), first_video_stream(out)
        self.assertEqual((a["width"], a["height"]), (b["width"], b["height"]))
        self.assertEqual(b["pix_fmt"], "yuv420p10le")
        count = lambda ss, kind: sum(1 for s in ss if s["codec_type"] == kind)
        for kind in ("audio", "subtitle"):
            self.assertEqual(count(src, kind), count(out, kind), kind)
        tail = {"data_djmd.mp4": "按清单丢弃：数据轨（djmd）", "data_gpmd.mp4": "（gpmd）已保留", "p422_10bit.mov": "4:2:2 → 4:2:0", "bits12.mp4": "12-bit → 10-bit"}
        if name == "cover.mp4":                 # ExifTool carries it over as a tag
            kept = any(s["disposition"]["attached_pic"] for s in out)
            self.assertEqual(kept, bool(TOOLS.exiftool))
            self.assertIn("封面图保留" if kept else "按清单丢弃：封面图", notes)
        if name in tail:
            self.assertIn(tail[name], notes)
        if name == "portrait.mp4":
            self.assertEqual(abs(self.probe(r.output).rotation), 90)
        if name == "timecode.mov":
            self.assertEqual([s["tags"]["timecode"] for s in out if s["codec_tag_string"] == "tmcd"], ["01:02:03:04"])
        if name == "hdr10.mp4":
            i = self.probe(r.output)
            self.assertEqual((i.transfer, bool(i.mastering), bool(i.content_light)), ("smpte2084", True, True))
        if name == "full_range.mp4":
            self.assertEqual(b["color_range"], "pc")
        if name == "vfr.mp4":
            self.assertEqual((a["nb_frames"], self.probe(r.output).is_vfr), (b["nb_frames"], True))


@unittest.skipUnless(test_ffmpeg.READY and backends.select_backend("gpu", "hevc", TOOLS, load_presets())[1] != "hevc-cpu",
                     "needs an NVIDIA card with HEVC encoding")
class TestClipsOnGpu(TestClipsOnCpu):
    mode = "gpu"


if __name__ == "__main__":
    unittest.main()
