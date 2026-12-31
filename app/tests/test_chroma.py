"""The option 色度抽样 (4:2:0 / 4:2:2 / 4:4:4). Run: py -3 -m unittest discover tests"""
import unittest
from unittest import mock

import test_ffmpeg
import test_robust
import test_safety
import test_verify
from vidpack import cli, options, verify
from vidpack.core import backends, pipeline
from vidpack.core.config import load_presets

try:
    GPU = test_ffmpeg.READY and backends.select_backend("gpu", "hevc", test_ffmpeg.TOOLS, load_presets())[1] == "hevc-gpu"
except RuntimeError:
    GPU = False


class TestChoice(test_robust.Batch):
    """Which chroma each file gets, with fake encodes."""

    def setUp(self):
        super().setUp()
        self.pix_fmts = []
        p = mock.patch.object(backends, "chroma_problem", lambda *a: None)
        p.start()
        self.addCleanup(p.stop)

    def fake_probe(self, path, ffprobe, et):
        i = super().fake_probe(path, ffprobe, et)
        for c in ("422", "444"):
            if c in path.name:
                i.video["pix_fmt"] = f"yuv{c}p10le"
        return i

    def fake_ffmpeg(self, cmd, expect, idx):
        self.pix_fmts.append(cmd[cmd.index("-pix_fmt") + 1])
        return super().fake_ffmpeg(cmd, expect, idx)

    def one(self, name, **kw):
        self.out = self.root / f"out_{name}_{'_'.join(map(str, kw.values()))}"
        for p in self.src.iterdir():
            p.unlink()
        self.add(name + ".mp4")
        self.pix_fmts.clear()
        r = self.compress(larger="keep", **kw).results[0]
        return self.pix_fmts[-1], self.rows()[-1]["out_chroma"], r

    def test_default_is_420_as_before(self):
        for kw in ({}, {"chroma": "420"}):
            fmt, rec, r = self.one("a422", **kw)
            self.assertEqual((fmt, rec, r.quality), ("p010le", "420", 28))         # 4:2:2 bonus -1
            self.assertIn("色度 4:2:2 → 4:2:0", r.notes)

    def test_kept_without_the_bonus(self):
        fmt, rec, r = self.one("a422", chroma="422")
        self.assertEqual((fmt, rec, r.quality, r.notes), ("p210le", "422", 29, []))
        fmt, rec, r = self.one("a444", chroma="444")
        self.assertEqual((fmt, rec, r.quality, r.notes), ("yuv444p16le", "444", 29, []))
        fmt, rec, r = self.one("a444", chroma="422")
        self.assertEqual((fmt, rec, r.quality, r.notes), ("p210le", "422", 29, ["色度 4:4:4 → 4:2:2"]))

    def test_never_more_than_the_original_has(self):
        fmt, rec, r = self.one("a", chroma="422")
        self.assertEqual((fmt, rec, r.quality), ("p010le", "420", 29))
        self.assertTrue(any("原片是 4:2:0" in m and "4:2:2" in m for m in self.log), self.log)
        self.assertEqual(self.one("a422", chroma="444")[:2], ("p210le", "422"))

    def test_prediction_depends_on_the_chroma_really_used(self):
        kw = dict(auto_cq=True, full_check=False)
        self.add("a.mp4")
        self.run_it(full_check=False)
        self.compress(chroma="422", **kw)                    # a 4:2:0 original: the encode is the same
        self.assertEqual(self.encodes, [])
        (self.src / "a.mp4").unlink()
        self.add("b422.mp4", b"other")
        self.run_it(full_check=False)
        self.compress(chroma="422", **kw)
        self.assertNotEqual(self.encodes, [])

    def test_changed_setting_counts_as_changed(self):
        self.add("a422.mp4")
        self.compress()
        self.assertEqual(self.compress(redo_changed=True).results[0].status, "跳过")
        self.assertNotEqual(self.compress(redo_changed=True, chroma="422").results[0].status, "跳过")

    def test_chroma_a_file_needs_is_checked_too(self):
        """An RTX 40 card encodes 4:4:4 but not 4:2:2: a 4:2:2 file must stop the run before it starts."""
        self.add("a422.mp4")
        with mock.patch.object(backends, "chroma_problem", lambda t, a, c: "不行" if c == "422" else None):
            with self.assertRaisesRegex(ValueError, "不行"):
                self.compress(chroma="444")
        self.assertEqual(self.full_encodes, 0)


class TestRules(unittest.TestCase):
    def test_option(self):
        parse = lambda *a: cli.options_from_args(cli.build_parser().parse_args(a)).chroma
        self.assertEqual((parse(), parse("--chroma", "444")), ("420", "444"))
        st = options.defaults({})
        self.assertNotIn("--chroma", options.to_argv(st, load_presets()))
        self.assertEqual(parse(*options.to_argv(dict(st, chroma="422"), load_presets())), "422")
        o = options.BY_KEY["quality_offset"]
        for chroma, shown in (("420", True), ("422", False)):
            s = dict(st, chroma=chroma)
            self.assertEqual("4:2:2 素材" in options.value_text(o, s, options.context(s, load_presets())), shown)

    def test_finished_file_must_have_the_chosen_chroma(self):
        src = test_verify.info(pix_fmt="yuv422p10le")
        out = {c: test_verify.info(pix_fmt=f"yuv{c}p10le") for c in ("420", "422")}
        got = lambda c, want: " ".join(verify.header_problems(src, out[c], src.audio, 0, want))
        self.assertEqual((got("422", "422"), got("420", "420")), ("", ""))
        self.assertIn("色度", got("420", "422"))
        self.assertIn("色度", got("422", "420"))

    def test_encoders_that_only_do_420(self):
        for preset in ("av1-cpu", "av1-gpu"):
            args = load_presets()["presets"][preset]["args"]
            for c in ("422", "444"):
                self.assertIn("只支持 4:2:0", backends.chroma_problem(None, args, c))
            self.assertIsNone(backends.chroma_problem(None, args, "420"))


@unittest.skipUnless(test_ffmpeg.READY, "needs FFmpeg with libx264, libx265 and libvmaf")
class TestRealOutput(test_safety.Real):
    def source(self):
        self.make("a.mov", *test_ffmpeg.VIDEO, "-c:v", "libx264", "-crf", "4", "-pix_fmt", "yuv444p10le")
        self.protect()

    def check(self, mode, codec, wanted):
        self.source()
        for chroma in wanted:
            with self.subTest(chroma):
                self.out = self.root / chroma
                r = self.compress(mode=mode, codec=codec, chroma=chroma, larger="keep").results[0]
                self.assertIn(r.status, ("成功", "比原文件大"), r.notes)
                i = self.probe(r.output)
                self.assertEqual((i.chroma, i.bit_depth), (chroma, 10))
        self.assert_untouched()

    def refuse(self, mode, codec):
        self.source()
        for chroma in ("422", "444"):
            with self.subTest(chroma), self.assertRaisesRegex(ValueError, "4:2:0"):
                self.compress(mode=mode, codec=codec, chroma=chroma)
            self.assertEqual(list(self.out.rglob("*")) if self.out.exists() else [], [])

    def test_x265(self):
        self.check("cpu", "hevc", ("420", "422", "444"))

    def test_svt_av1(self):
        self.check("cpu", "av1", ("420",))

    def test_svt_av1_refuses_the_rest(self):
        self.refuse("cpu", "av1")

    @unittest.skipUnless(GPU, "needs an NVIDIA card")
    def test_nvenc_hevc(self):
        args = load_presets()["presets"]["hevc-gpu"]["args"]
        able = [c for c in ("420", "422", "444") if not backends.chroma_problem(test_ffmpeg.TOOLS, args, c)]
        self.check("gpu", "hevc", able)

    @unittest.skipUnless(GPU, "needs an NVIDIA card")
    def test_nvenc_av1(self):
        self.refuse("gpu", "av1")

    def test_automatic_cq_keeps_422(self):
        self.source()
        r = self.compress(chroma="422", auto_cq=True, larger="keep").results[0]
        self.assertIn("整片试编码", r.q_note)
        self.assertEqual(self.probe(r.output).chroma, "422")


if __name__ == "__main__":
    unittest.main()
