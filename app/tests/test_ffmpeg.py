"""The parts fakes cannot check, on 2-second made-up clips with the real FFmpeg (CPU encoder).
Skipped when FFmpeg is not found. Run: py -3 -m unittest discover tests"""
import subprocess
import tempfile
import unittest
from pathlib import Path

from vidpack.core import compare, quality
from vidpack.core.config import ConfigError, load_presets, load_settings
from vidpack.core.events import LogEvent, Reporter
from vidpack.core.pipeline import BatchRunner, JobOptions
from vidpack.core.probe import probe_file
from vidpack.core.tools import ToolNotFound, find_tools, has_encoder, has_filter

try:
    TOOLS = find_tools(load_settings())
    READY = all(has_encoder(TOOLS.ffmpeg, e) for e in ("libx265", "libx264")) and has_filter(TOOLS.ffmpeg, "libvmaf")
except (ConfigError, ToolNotFound, OSError):
    TOOLS, READY = None, False

VIDEO = ["-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=2"]
AUDIO = ["-f", "lavfi", "-i", "sine=f=440:d=2"]
X264 = ["-c:v", "libx264", "-crf", "4", "-pix_fmt", "yuv420p", "-c:a", "aac"]


@unittest.skipUnless(READY, "needs FFmpeg with libx264, libx265 and libvmaf")
class TestRealFFmpeg(unittest.TestCase):
    def setUp(self):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        self.root = Path(box.name)
        self.src, self.out = self.root / "in", self.root / "out"
        self.src.mkdir()
        self.log = []

    def make(self, name, *args):
        path = self.src / name
        subprocess.run([TOOLS.ffmpeg, "-v", "error", "-y", *args, str(path)], check=True, stdin=subprocess.DEVNULL)
        return path

    def compress(self, **kw):
        settings = dict(load_settings(), logs={"dir": str(self.root / "logs")})
        rep = Reporter(lambda ev: self.log.append(ev) if isinstance(ev, LogEvent) else None)
        opt = JobOptions(**dict(dict(input_dir=self.src, output_dir=self.out, mode="cpu", codec="hevc"), **kw))
        return BatchRunner(opt, settings, load_presets(), TOOLS, rep).run()

    def probe(self, path):
        return probe_file(path, TOOLS.ffprobe)

    def test_late_video_stays_in_sync(self):
        """Video that starts 0.5 s after the audio, with and without reusing the whole-file trial."""
        src = self.make("late.mov", "-itsoffset", "0.5", *VIDEO, *AUDIO, *X264)
        self.assertAlmostEqual(self.probe(src).video_delay, 0.5, places=2)
        for auto in (False, True):
            with self.subTest(auto=auto):
                self.out = self.root / f"out_{auto}"
                r = self.compress(auto_cq=auto, larger="keep").results[0]
                self.assertEqual("整片试编码" in r.q_note, auto)
                out = self.probe(r.output)
                self.assertAlmostEqual(out.video_delay, 0.5, places=2)
                self.assertEqual(len(out.audio), 1)

    def test_rotation_colour_and_checks(self):
        plain = self.make("plain.mp4", *VIDEO, *AUDIO, *X264, "-colorspace", "bt709", "-color_trc", "bt709",
                          "-color_primaries", "bt709")
        self.make("turned.mp4", "-display_rotation", "90", "-i", str(plain), "-c", "copy")
        s = self.compress(larger="keep")
        turned = next(r for r in s.results if r.rel_source == "turned.mp4")
        self.assertEqual(abs(self.probe(turned.output).rotation), 90)
        self.assertEqual([r.notes for r in s.results if r.status == "成功"], [[]] * s.count("成功"))
        self.assertEqual([e.message for e in self.log if "不一致" in e.message or "时长" in e.message], [])

    def test_hdr_colour_and_audio(self):
        """HLG tags and 4:2:2 10-bit, and PCM audio that MP4 players cannot take."""
        self.make("hlg.mov", *VIDEO, *AUDIO, "-vf", "format=yuv422p10le,setparams=color_primaries=bt2020:"
                  "color_trc=arib-std-b67:colorspace=bt2020nc:range=tv", "-c:v", "libx264", "-crf", "4",
                  "-c:a", "pcm_s16le")
        r = self.compress(larger="keep").results[0]
        out = self.probe(r.output)
        self.assertEqual((r.hdr_type, r.notes), ("HLG", ["色度 4:2:2 → 4:2:0"]))
        self.assertEqual([out.color(k) for k in ("color_primaries", "color_transfer", "color_space")],
                         ["bt2020", "arib-std-b67", "bt2020nc"])
        self.assertEqual((out.pix_fmt, out.audio[0]["codec_name"]), ("yuv420p10le", "aac"))

    def test_quick_test_stops_early(self):
        self.make("a.mp4", *VIDEO, *AUDIO, *X264)
        r = self.compress(larger="keep", test_seconds=1).results[0]
        self.assertAlmostEqual(self.probe(r.output).duration, 1.0, delta=0.15)

    def test_unreadable_file_does_not_stop_the_others(self):
        self.make("good.mp4", *VIDEO, *X264)
        (self.src / "empty.mp4").write_bytes(b"")
        s = self.compress(larger="keep")
        self.assertEqual({r.rel_source: r.status == "失败" for r in s.results}, {"good.mp4": False, "empty.mp4": True})

    def test_times_count_from_the_container_start(self):
        """Camera .MTS files do not start at 0: sampling and screenshots must not depend on that."""
        a = self.make("a.ts", *VIDEO, *X264, "-g", "15", "-output_ts_offset", "100")
        b = self.make("b.mp4", "-i", str(a), *X264)
        self.assertTrue(all(n > 0 for _, n in quality.complexity_windows(TOOLS.ffprobe, a, 0, 2.0, 1)))
        shot = compare.shots(TOOLS.ffmpeg, a, b, [1.0], self.root / "shots")[0]
        self.assertTrue(shot.aligned, shot.describe())


if __name__ == "__main__":
    unittest.main()
