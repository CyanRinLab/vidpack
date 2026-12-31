"""The option 素材类型: a label chosen by hand (LOG / SDR). It changes the name, the statistics and the
record, never the picture or its colour tags. Run: py -3 -m unittest discover tests"""
import os
import unittest

import test_ffmpeg
import test_robust
import test_safety
from vidpack import cli, options
from vidpack.core.config import load_presets

COLOUR = ("color_primaries", "color_transfer", "color_space", "color_range")


class TestLabel(test_robust.Batch):
    def test_log_by_hand(self):
        self.add("a.mp4")
        r = self.compress(force_type="LOG").results[0]
        note = "手动指定 LOG，自动识别为 SDR"
        self.assertTrue(r.output.stem.endswith("_LOG"), r.output)
        self.assertIn(note, r.notes)
        self.assertTrue(any(note in m for m in self.log))
        rec = self.rows()[-1]
        self.assertEqual((rec["hdr_type"], rec["type_source"], rec["auto_type"]), ("LOG", "手动", "SDR"))
        self.assertIn(" | LOG | ", rec["class_key"])
        self.assertIn(note, rec["notes"])
        self.assertEqual(self.entries()["a.mp4"]["type"], "LOG")

    def test_automatic_is_as_before(self):
        self.add("a.mp4")
        for kw in ({}, {"force_type": "auto"}):
            self.out = self.root / f"out{len(kw)}"
            r = self.compress(**kw).results[0]
            self.assertTrue(r.output.stem.endswith("_SDR"), r.output)
            self.assertEqual(r.notes, [])
            rec = self.rows()[-1]
            self.assertEqual((rec["hdr_type"], rec["type_source"], rec["auto_type"]), ("SDR", "自动", "SDR"))

    def test_same_answer_by_hand_is_no_remark(self):
        self.add("a.mp4")
        self.assertEqual(self.compress(force_type="SDR").results[0].notes, [])
        self.assertEqual(self.rows()[-1]["type_source"], "手动")

    def test_copied_original_gets_the_label_too(self):
        self.add("eff.mp4")
        r = self.compress(force_type="LOG").results[0]
        self.assertEqual((r.encoder, r.output.stem.endswith("_LOG")), ("直接复制", True))
        self.assertIn("手动指定 LOG，自动识别为 SDR", r.notes)

    def test_hdr_is_never_searched_whatever_the_label(self):
        self.add("hlg.mp4")
        r = self.compress(auto_cq=True, force_type="SDR").results[0]
        self.assertEqual((self.encodes, r.output.stem.endswith("_SDR")), ([], True))

    def test_log_and_graded_versions_do_not_share_a_name(self):
        """The same shot twice in one output folder: the original (LOG) and the graded file (SDR)."""
        for name in ("a.mp4", "b.mp4"):
            os.utime(self.add(name, name.encode()), (1.6e9, 1.6e9))
        self.compress(force_type="LOG")
        self.src = self.root / "graded"
        self.src.mkdir()
        os.utime(self.add("c.mp4", b"graded"), (1.6e9, 1.6e9))
        first = {n: (self.out / n).read_bytes() for n in self.mp4s()}
        self.compress()
        names = [n[:-4].split("_UNK_")[1] for n in self.mp4s()]
        self.assertEqual(names, ["LOG", "LOG_2", "SDR"])
        self.assertEqual({n: (self.out / n).read_bytes() for n in first}, first)

    def test_prediction_is_used_again_after_a_change_of_label(self):
        self.add("a.mp4")
        self.run_it(predict_only=True, full_check=False)
        r = self.compress(auto_cq=True, full_check=False, force_type="LOG").results[0]
        self.assertEqual((self.encodes, r.q_note), ([], "使用预测结果"))


class TestOption(unittest.TestCase):
    def parse(self, *argv):
        return cli.options_from_args(cli.build_parser().parse_args(argv)).force_type

    def test_command_line(self):
        self.assertEqual([self.parse(), self.parse("--type", "LOG"), self.parse("--type", "SDR")], ["auto", "LOG", "SDR"])
        for old in ("HDR", "HLG", "DV"):                         # accepted before the option existed
            self.assertEqual(self.parse("--type", old), old)

    def test_menu_and_window(self):
        o = options.BY_KEY["force_type"]
        self.assertEqual((o["label"], [c["value"] for c in o["choices"]]), ("素材类型", ["auto", "LOG", "SDR"]))
        st = options.defaults({})
        self.assertNotIn("--type", options.to_argv(st, load_presets()))
        self.assertEqual(self.parse(*options.to_argv(dict(st, force_type="LOG"), load_presets())), "LOG")
        self.assertEqual(options.remembered(dict(st, force_type="LOG"))["force_type"], "LOG")


@unittest.skipUnless(test_ffmpeg.READY, "needs FFmpeg with libx264, libx265 and libvmaf")
class TestColourTags(test_safety.Real):
    def test_colour_tags_stay_as_in_the_original(self):
        v = test_ffmpeg.VIDEO
        tags = lambda p, t, m: ["-vf", f"format=yuv420p10le,setparams=color_primaries={p}:color_trc={t}:colorspace={m}:range=tv",
                                "-c:v", "libx264", "-crf", "4"]
        self.make("sdr.mp4", *v, *tags("bt709", "bt709", "bt709"))
        self.make("hlg.mp4", *v, *tags("bt2020", "arib-std-b67", "bt2020nc"))
        self.make("plain.mp4", *v, "-c:v", "libx264", "-crf", "4", "-pix_fmt", "yuv420p")
        self.protect()
        for r in self.compress(larger="keep", force_type="LOG").results:
            with self.subTest(r.rel_source):
                a, b = self.probe(r.source), self.probe(r.output)
                stated = [k for k in COLOUR if a.color(k)]
                self.assertEqual([a.color(k) for k in stated], [b.color(k) for k in stated])
                self.assertEqual([k for k in COLOUR[:3] if b.color(k)], [k for k in stated if k != "color_range"])
                self.assertIn("_LOG", r.output.stem)
        self.assert_untouched()


if __name__ == "__main__":
    unittest.main()
