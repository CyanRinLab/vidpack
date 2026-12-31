"""The processing tag written into finished files (real FFmpeg + ExifTool, 2-second clips).
Run: py -3 -m unittest discover tests"""
import datetime
import getpass
import re
import unittest
from dataclasses import replace
from unittest import mock

import test_ffmpeg
import test_safety
from vidpack import cli, options
from vidpack.core import metadata, pipeline, quality, tag
from vidpack.core.exiftool import ExifTool
from vidpack.core.history import History

TOOLS, V, A, X264 = test_safety.test_ffmpeg.TOOLS, test_safety.V, test_safety.A, test_safety.X264


class TestText(unittest.TestCase):
    def test_one_line_and_nothing_that_breaks_it(self):
        t = tag.build(id="ab", encoder="x;y\nz", cq=31, limit=None)
        self.assertEqual(t, "id=ab;encoder=x_y_z;cq=31")
        self.assertEqual(tag.parse(t), {"id": "ab", "encoder": "x_y_z", "cq": "31"})
        self.assertEqual((tag.parse(""), tag.parse("nonsense;;a=")), ({}, {"a": ""}))

    def test_ids_are_random(self):
        ids = {tag.new_id() for _ in range(50)}
        self.assertEqual(len(ids), 50)
        self.assertTrue(all(re.fullmatch(r"[0-9a-f]{16}", i) for i in ids))

    def test_version_without_git(self):
        tag.version.cache_clear()
        self.addCleanup(tag.version.cache_clear)
        with mock.patch.object(tag, "run", side_effect=OSError):
            self.assertRegex(tag.version(), r"^[0-9.]+$")

    def test_option(self):
        parse = lambda *a: cli.options_from_args(cli.build_parser().parse_args(a))
        self.assertEqual((parse().write_tag, parse("--no-tag").write_tag), (True, False))
        self.assertIn("write_tag", options.remembered(options.defaults({})))


@unittest.skipUnless(TOOLS and TOOLS.exiftool, "needs ExifTool")
class TestTag(test_safety.Real):
    def one(self, *extra, name="My Secret Clip.mov"):
        self.clip = self.make(name, *V, *A, *X264, *extra)
        self.protect()

    def tags(self, path):
        """(the tag as ffprobe shows it, as ExifTool shows it without any configuration)."""
        ff = tag.read(self.probe(path).format_tags)
        return ff, ExifTool(TOOLS.exiftool).read(path).get("Keys:Vidpack")

    def rec(self):
        return History(self.root / "logs").rows()[-1]

    def go(self, **kw):
        r = self.compress(**dict(dict(cq_mode="manual", manual_cq=38), **kw)).results[0]
        self.assert_untouched()
        return r

    def untagged(self, r):
        self.assertEqual(self.tags(r.output), (None, None))
        self.assertEqual((self.rec()["record_id"], self.rec()["tag"]), (None, None))

    def test_content(self):
        self.one("-metadata", "make=CamMake", "-metadata", "model=CamModel", "-movflags", "+use_metadata_tags")
        r = self.go(force_type="LOG")
        self.assertEqual(r.status, "成功", r.notes)
        ff, et = self.tags(r.output)
        self.assertEqual(ff, et)
        self.assertNotIn("\n", ff)
        got, rec = tag.parse(ff), self.rec()
        self.assertEqual((rec["record_id"], rec["tag"]), (got["id"], "已写入"))
        self.assertEqual(got.pop("vidpack"), tag.version())
        self.assertEqual(got.pop("date"), datetime.datetime.now(datetime.timezone.utc).date().isoformat())
        got.pop("id")
        self.assertEqual(got, {"encoder": "libx265", "preset": "hevc-cpu/slow", "chroma": "420", "type": "LOG",
                               "type_source": "manual", "cq_mode": "manual", "cq": "38"})
        out = self.probe(r.output).format_tags                          # the other keys are still paired rightly
        self.assertEqual((out.get("com.apple.quicktime.make"), out.get("com.apple.quicktime.model")),
                         ("CamMake", "CamModel"))

    def test_nothing_private(self):
        self.one()
        text = self.tags(self.go().output)[0].lower()
        for bad in (getpass.getuser(), "secret", "clip", str(self.root), "\\", ":", "/in", "/out"):
            self.assertNotIn(bad.lower(), text)

    def test_automatic_search(self):
        self.one()
        r = self.go(cq_mode="auto", manual_cq=None, auto_lo=40, auto_hi=42, target_mean=1.0, target_p5=1.0,
                    low_frame_vmaf=1.0)
        got, rec = tag.parse(self.tags(r.output)[0]), self.rec()
        self.assertEqual({k: got[k] for k in ("cq_mode", "cq_range", "cq", "limit", "search", "type_source")},
                         {"cq_mode": "auto", "cq_range": "40-42", "cq": "42", "limit": "upper",
                          "search": str(pipeline.SEARCH_VERSION), "type_source": "auto"})
        self.assertEqual((rec["final_q"], rec["limit_hit"]), (42, "上限"))

    def test_step_down_has_the_new_cq(self):
        self.clip = self.make("a.mp4", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=10:d=25", *X264)
        self.protect()

        def check(runner, it, out_path, res, ck):
            ck.update(q_before=res.quality, trigger="x")
            return res.quality - 1
        with mock.patch.object(pipeline.BatchRunner, "_full_check", check):
            r = self.go(cq_mode="auto", manual_cq=None, auto_lo=39, auto_hi=42, target_mean=1.0, target_p5=1.0)
        got = tag.parse(self.tags(r.output)[0])
        self.assertEqual((got["cq"], got.get("limit"), r.quality, got["id"]), ("41", "none", 41, self.rec()["record_id"]))

    def test_not_in_copies(self):
        self.one()
        r = self.go(manual_cq=1, larger="copy")
        self.assertEqual((r.encoder, r.output.read_bytes() == self.clip.read_bytes()), ("直接复制", True))
        self.untagged(r)

    def test_not_in_copies_of_efficient_originals(self):
        self.clip = self.make("e.mp4", *V, "-c:v", "libx265", "-crf", "45", "-x265-params", "log-level=error")
        self.protect()
        r = self.go(efficient="copy")
        self.assertEqual(r.encoder, "直接复制")
        self.untagged(r)

    def test_not_in_a_larger_file_that_is_kept(self):
        self.one()
        r = self.go(manual_cq=1, larger="keep")
        self.assertEqual(r.status, "比原文件大")
        self.untagged(r)

    def test_not_in_rejected_files(self):
        self.one()
        with mock.patch.object(pipeline.verify, "check_output", lambda *a: (0.1, ["bad"])):
            r = self.go()
        self.assertEqual(r.status, "成品检查失败")
        self.untagged(r)
        bad, = (self.root / "logs" / "failed").iterdir()
        self.assertEqual(self.tags(bad), (None, None))
        self.assertGreater(self.probe(bad).duration, 1.5)

    def test_switched_off(self):
        self.one()
        self.untagged(self.go(write_tag=False))

    def test_without_exiftool(self):
        self.one()
        with mock.patch.object(test_ffmpeg, "TOOLS", replace(TOOLS, exiftool=None)):
            r = self.go()
        self.assertEqual((r.status, self.tags(r.output)), ("成功", (None, None)))
        self.assertIn("没写", self.rec()["tag"])

    def test_missing_or_wrong_only_noted(self):
        self.one()
        real = metadata.copy_tags
        for text, want in ((None, "没有"), ("id=0000000000000000", "对不上")):
            with self.subTest(want), mock.patch.object(metadata, "copy_tags",
                                                       lambda et, s, d, m, t: real(et, s, d, m, text)):
                self.out = self.root / want
                r = self.go()
                self.assertEqual(r.status, "成功", r.notes)
                self.assertTrue(r.output.is_file())
                self.assertIn(want, self.rec()["tag"])
                self.assertTrue(any(want in n for n in r.notes))

    def test_tag_of_an_earlier_compression_is_not_carried_over(self):
        self.one()
        first = self.go().output
        old = tag.parse(self.tags(first)[0])["id"]
        self.src = self.root / "again"
        self.src.mkdir()
        (self.src / "b.mp4").write_bytes(first.read_bytes())
        for kw in (dict(), dict(write_tag=False), dict(no_exiftool=True)):
            with self.subTest(kw):
                self.out = self.root / f"o{len(list(self.root.iterdir()))}"
                tools = replace(TOOLS, exiftool=None) if kw.pop("no_exiftool", False) else TOOLS
                with mock.patch.object(test_ffmpeg, "TOOLS", tools):
                    r = self.compress(cq_mode="manual", manual_cq=51, efficient="encode", input_dir=self.src,
                                      **kw).results[0]
                self.assertEqual(r.status, "成功", r.notes)
                self.assertNotIn(old, str(self.tags(r.output)))

    def test_comment_is_left_alone(self):
        for name, extra in (("none.mov", []), ("own.mov", ["-metadata", "comment=My own words"]),
                            ("own.mp4", ["-metadata", "comment=My own words"])):
            with self.subTest(name):
                self.src, self.out = self.root / f"in_{name}", self.root / f"out_{name}"
                self.src.mkdir()
                self.one(*extra, name=name)
                r = self.go()
                self.assertEqual(self.probe(r.output).format_tags.get("comment"),
                                 "My own words" if extra else None)
                self.assertNotIn("Original filename", str(ExifTool(TOOLS.exiftool).read(r.output)))


if __name__ == "__main__":
    unittest.main()
