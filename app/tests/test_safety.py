"""Originals are never touched, existing files never overwritten, damaged files never accepted.
Run: py -3 -m unittest discover tests"""
import hashlib
import os
import stat
import subprocess
import unittest
from pathlib import Path
from unittest import mock

import test_ffmpeg
import test_robust
from vidpack.core import pipeline
from vidpack.core.manifest import FAILED


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Originals:
    """Every original is read-only while a test runs, and must have the same bytes afterwards."""

    def protect(self):
        self.before = {p: sha(p) for p in self.src.rglob("*") if p.is_file()}
        for p in self.before:
            os.chmod(p, stat.S_IREAD)
        self.addCleanup(lambda: [os.chmod(p, stat.S_IWRITE | stat.S_IREAD) for p in self.before if p.exists()])

    def assert_untouched(self):
        self.assertEqual({p: sha(p) for p in self.before}, self.before)


class TestNothingIsOverwritten(Originals, test_robust.Batch):
    """With fake encodes: what is already on the disk stays as it is."""

    def test_partial_that_is_a_hard_link_to_the_original(self):
        """A1"""
        src = self.add("a.mp4")
        name = self.compress(larger="keep", output_dir=self.root / "probe").results[0].out_name
        self.out.mkdir()
        link = self.out / (Path(name).stem + ".partial.mp4")
        os.link(src, link)
        before = sha(src)
        for larger in ("keep", "copy"):
            r = self.compress(larger=larger).results[0]
            self.assertEqual(sha(src), before)
            self.assertEqual(r.status, "失败")
            self.assertIn("partial", " ".join(r.notes))
            self.assertIn("硬链接", " ".join(r.notes))
            self.assertTrue(os.path.samefile(src, link))         # refused, not deleted either
        self.assertEqual(self.mp4s(), [link.name])

    def test_partial_of_somebody_else_is_refused_and_kept(self):
        """A1, for an encode and for a copied original"""
        for src_name in ("a.mp4", "eff.mp4"):
            with self.subTest(src_name):
                self.out = self.root / ("out_" + src_name)
                self.add(src_name)
                name = next(r for r in self.compress(larger="keep", output_dir=self.root / ("probe_" + src_name)).results
                            if r.rel_source == src_name).out_name
                self.out.mkdir()
                old = self.out / (Path(name).stem + ".partial.mp4")
                old.write_bytes(b"somebody else's")
                r = next(r for r in self.compress(larger="keep").results if r.rel_source == src_name)
                self.assertEqual((r.status, old.read_bytes()), ("失败", b"somebody else's"))

    def test_same_folder_under_another_name(self):
        """A2: the output folder is the input folder, reached through another path"""
        self.add("a.mp4")
        self.out = self.root / "alias"
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(self.out), str(self.src)], capture_output=True) \
            if os.name == "nt" else os.symlink(self.src, self.out)
        self.addCleanup(lambda: os.rmdir(self.out) if os.name == "nt" else os.unlink(self.out))
        self.assertTrue(os.path.samefile(self.src, self.out), r)
        with mock.patch.object(Path, "resolve", lambda p, strict=False: Path(os.path.abspath(p))):   # as for \\host\share
            self.assertRaises(ValueError, self.compress)
        self.assertEqual([p.name for p in self.src.iterdir()], ["a.mp4"])

    def test_another_video_under_the_same_source_name(self):
        """B3: a.mp4 was replaced by another recording of the same minute"""
        src = self.add("a.mp4")
        os.utime(src, (1.7e9, 1.7e9))
        first = self.compress(larger="keep").results[0].output
        first.write_bytes(b"the only copy of the first video")
        src.write_bytes(b"another video" * 90_000)
        os.utime(src, (1.7e9 + 1, 1.7e9 + 1))
        second = self.compress(larger="keep").results[0].output
        self.assertEqual(first.read_bytes(), b"the only copy of the first video")
        self.assertNotEqual(first, second)
        self.assertFalse([m for m in self.log if "已经存在" in m])            # known before, shown in the preview
        self.assertTrue(second.name.endswith("_2.mp4"), second.name)

    def test_redo_and_quick_test_keep_the_earlier_file(self):
        """B3"""
        self.add("a.mp4")
        for kw in (dict(larger="keep"), dict(larger="keep", redo_changed=True, quality_offset=1),
                   dict(test_seconds=20), dict(test_seconds=20)):
            r = self.compress(**kw).results[0]
            self.assertEqual(r.output.stat().st_size, 600_000)
            r.output.write_bytes(b"kept")
        self.assertEqual([p.read_bytes() for p in self.out.glob("*.mp4")], [b"kept"] * 4)

    def test_file_that_appears_while_encoding(self):
        """B4: for an encode, a copied original, and an original copied because the encode was larger"""
        for src_name, larger in (("a.mp4", "keep"), ("eff.mp4", "keep"), ("b.mov", "copy")):
            with self.subTest(src_name):
                self.out = self.root / ("out_" + src_name)
                for p in self.src.iterdir():
                    p.unlink()
                src = self.add(src_name)
                name = Path(self.compress(larger=larger, output_dir=self.root / ("probe_" + src_name))
                            .results[0].out_name)
                real, done = pipeline.shutil.copyfile, []

                def appear():
                    if not done:
                        for suffix in (".mp4", ".mov"):
                            done.append(self.out / (name.stem + suffix))
                            done[-1].write_bytes(b"new arrival")

                def ffmpeg(runner, cmd, expect, idx):
                    appear()
                    Path(cmd[-1]).write_bytes(b"x" * (10 ** 6 if larger == "copy" else 600_000))
                    return 0, ""

                def copyfile(a, b, **k):
                    appear()
                    return real(a, b, **k)
                with mock.patch.object(pipeline.BatchRunner, "_run_ffmpeg", ffmpeg), \
                        mock.patch.object(pipeline.shutil, "copyfile", copyfile):
                    r = self.compress(larger=larger).results[0]
                self.assertEqual({p.read_bytes() for p in done}, {b"new arrival"})
                self.assertNotIn(r.status, ("失败",), r.notes)
                self.assertTrue(r.output.stem.endswith("_2"), r.output.name)
                self.assertEqual(self.entries()[src_name]["output"], r.output.name)
                if src_name != "a.mp4":
                    self.assertEqual(sha(r.output), sha(src))

    def test_first_output_replaced_by_somebody_during_the_whole_file_check(self):
        """B4: the step-down may replace the first output of this run, not a file somebody put there"""
        self.add("a.mp4")
        real = pipeline.BatchRunner._full_check

        def full_check(runner, it, out_path, *a):
            q = real(runner, it, out_path, *a)
            out_path.unlink()
            out_path.write_bytes(b"somebody else's")
            return q
        with mock.patch.object(pipeline.BatchRunner, "_full_check", full_check):
            r = self.compress(auto_cq=True).results[0]
        self.assertEqual({p.read_bytes()[:15] for p in self.out.glob("*.mp4")}, {b"somebody else's", b"x" * 15})
        self.assertTrue(r.output.name.endswith("_2.mp4"))

    def test_original_that_changes_during_the_encode(self):
        """B6: for an encode and for a copy"""
        for src_name in ("a.mp4", "eff.mp4"):
            with self.subTest(src_name):
                self.out = self.root / ("out_" + src_name)
                src = self.add(src_name)
                real = pipeline.shutil.copyfile

                def grow():
                    with open(src, "ab") as fh:
                        fh.write(b"more")

                def ffmpeg(runner, cmd, expect, idx):
                    if str(src) in cmd:
                        grow()
                    Path(cmd[-1]).write_bytes(b"x" * 600_000)
                    return 0, ""

                def copyfile(a, b, **k):
                    r = real(a, b, **k)
                    grow()
                    return r
                with mock.patch.object(pipeline.BatchRunner, "_run_ffmpeg", ffmpeg), \
                        mock.patch.object(pipeline.shutil, "copyfile", copyfile):
                    r = next(r for r in self.compress(larger="keep").results if r.rel_source == src_name)
                self.assertEqual(r.status, "失败", r.notes)
                self.assertIn("原片", " ".join(r.notes))
                self.assertFalse((self.out / r.out_name).exists())
                self.assertEqual(self.entries()[src_name]["status"], FAILED)
                src.unlink()

    def test_original_that_changed_after_the_preview(self):
        """B6"""
        src = self.add("a.mp4")
        real = pipeline.BatchRunner._make_plan

        def plan(runner, *a):
            p = real(runner, *a)
            with open(src, "ab") as fh:
                fh.write(b"more")
            return p
        with mock.patch.object(pipeline.BatchRunner, "_make_plan", plan):
            r = self.compress(larger="keep").results[0]
        self.assertEqual((r.status, self.full_encodes, self.mp4s()), ("失败", 0, []))


class Real(Originals, test_ffmpeg.TestRealFFmpeg):
    """Made-up clips through the real FFmpeg."""


for _n in [n for n in dir(test_ffmpeg.TestRealFFmpeg) if n.startswith("test_")]:
    setattr(Real, _n, None)

V, A, X264 = test_ffmpeg.VIDEO, test_ffmpeg.AUDIO, test_ffmpeg.X264


class TestDamagedOriginals(Real):
    """B1: reported as failed, with no output and no copy, whatever the options say."""

    def damaged(self, name, change, *args, **kw):
        src = self.make(name, *V, *A, *X264, *args)
        src.write_bytes(change(src.read_bytes()))
        self.protect()
        r = self.compress(**dict(dict(larger="copy"), **kw)).results[0]
        self.assertEqual((r.status, "原片损坏" in " ".join(r.notes)), ("失败", True), r.notes)
        self.assertEqual([p.name for p in self.out.iterdir()], ["vidpack_manifest.json"])
        self.assert_untouched()

    @staticmethod
    def wipe(b):
        m = len(b) // 2
        return b[:m] + bytes(3000) + b[m + 3000:]

    def test_cut_off_mp4(self):
        self.damaged("cut.mp4", lambda b: b[:len(b) * 6 // 10], "-movflags", "+faststart")

    def test_cut_off_mkv(self):
        self.damaged("cut.mkv", lambda b: b[:len(b) * 6 // 10])

    def test_bad_data_in_the_middle(self):
        self.damaged("bad.mp4", self.wipe)

    def test_a_damaged_efficient_original_is_not_copied(self):
        self.damaged("eff.mp4", self.wipe, "-c:v", "libx265", "-crf", "20", "-x265-params", "log-level=error",
                     efficient="copy")


if __name__ == "__main__":
    unittest.main()
