"""Things that break in the middle of a run, with the real FFmpeg: the originals (read-only here) keep their
bytes, the output folder never holds a partial or damaged file, and the record says what happened.
Run: py -3 -m unittest discover tests"""
import errno
import json
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import test_ffmpeg
import test_robust
import test_safety
from vidpack.core import metadata, pipeline
from vidpack.core.config import load_presets, load_settings
from vidpack.core.events import CancelToken, FileProgress, LogEvent, Reporter
from vidpack.core.history import History
from vidpack.core.manifest import CHECK_FAILED, DONE, FAILED, Manifest
from vidpack.core.pipeline import BatchRunner, JobOptions

NEEDS_EXIFTOOL = unittest.skipUnless(test_ffmpeg.TOOLS and test_ffmpeg.TOOLS.exiftool, "needs ExifTool")
LONG = ["-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=8"]
V, A, X264 = test_ffmpeg.VIDEO, test_ffmpeg.AUDIO, test_ffmpeg.X264


class TestFaults(test_safety.Real):
    def go(self, on_progress=None, tools=None, **kw):
        settings = dict(load_settings(), logs={"dir": str(self.root / "logs")})
        self.cancel = CancelToken()

        def listen(ev):
            if isinstance(ev, LogEvent):
                self.log.append(ev)
            elif isinstance(ev, FileProgress) and on_progress and ev.fraction > 0:
                on_progress(runner)
        opt = JobOptions(**dict(dict(input_dir=self.src, output_dir=self.out, mode="cpu", larger="copy"), **kw))
        runner = BatchRunner(opt, settings, load_presets(), tools or test_ffmpeg.TOOLS, Reporter(listen), self.cancel)
        s = runner.run()
        self.assertEqual([p.name for p in self.out.rglob("*") if "partial" in p.name], [])
        self.assert_untouched()
        return s

    def status(self, name):
        f = Manifest(self.out, self.root / "logs" / "manifests").path
        return json.loads(f.read_text(encoding="utf-8"))["entries"].get(name, {}).get("status") if f.exists() else None

    def outputs(self):
        return sorted(self.out.iterdir())

    def record(self):
        return History(self.root / "logs").rows()[-1]

    def one(self, name="a.mp4"):
        src = self.make(name, *V, *A, *X264)
        self.protect()
        return src

    # ---- FFmpeg dies / the user stops
    def test_ffmpeg_is_killed(self):
        self.make("a.mp4", *LONG, *X264)
        self.make("b.mp4", *V, *X264)
        self.protect()
        killed = []

        def kill(runner):
            if not killed:
                killed.append(runner._proc.pid)
                runner._proc.kill()
        s = self.go(kill, larger="keep")
        self.assertEqual((len(killed), s.results[0].status, self.status("a.mp4")), (1, "失败", FAILED))
        self.assertEqual(self.outputs(), [s.results[1].output])                # the next file is not affected
        self.assertEqual(self.go(larger="keep").results[0].status, "成功")      # tried again next time

    def test_user_stops(self):
        self.make("a.mp4", *LONG, *X264)
        self.protect()
        s = self.go(lambda runner: runner.cancel.cancel())
        self.assertEqual((s.cancelled, s.results[0].status), (True, "已取消"))
        self.assertEqual((self.outputs(), self.status("a.mp4")), ([], None))

    def test_user_stops_during_the_checks(self):
        self.one()
        for name in ("check_source", "check_output"):
            with self.subTest(name):
                real = getattr(pipeline.verify, name)

                def stop(*a):
                    self.cancel.cancel()
                    return real(*a)
                with mock.patch.object(pipeline.verify, name, stop):
                    s = self.go()
                self.assertEqual((s.cancelled, self.outputs(), self.status("a.mp4")), (True, [], None))

    # ---- ExifTool
    def test_no_exiftool(self):
        self.one()
        r = self.go(tools=replace(test_ffmpeg.TOOLS, exiftool=None), larger="keep").results[0]
        self.assertIn(r.status, ("成功", "比原文件大"))
        self.assertTrue(any("找不到 exiftool" in e.message for e in self.log))
        self.assertEqual(self.outputs(), [r.output])

    @NEEDS_EXIFTOOL
    def test_exiftool_fails_and_leaves_its_temporary_file(self):
        self.one()

        def broken(et, src, dst, *a):
            Path(str(dst) + "_exiftool_tmp").write_bytes(b"half")
            return "exit code 1"
        with mock.patch.object(metadata, "copy_tags", broken):
            r = self.go(larger="keep").results[0]
        self.assertEqual((self.outputs(), self.status("a.mp4")), ([r.output], DONE))
        self.assertIn("ExifTool 失败", self.record()["notes"])

    @NEEDS_EXIFTOOL
    def test_exiftool_damages_the_file(self):
        src = self.one()

        def damage(et, src_, dst, *a):
            dst.write_bytes(dst.read_bytes()[:-3000])
        with mock.patch.object(metadata, "copy_tags", damage):
            r = self.go().results[0]
        self.rejected(r, src)

    # ---- writing fails
    def rejected(self, r, src):
        self.assertEqual((r.status, self.status(src.name)), ("成品检查失败", CHECK_FAILED), r.notes)
        self.assertEqual([test_safety.sha(p) for p in self.outputs()], [test_safety.sha(src)])
        self.assertEqual(self.record()["status"], "成品检查失败")
        self.assertEqual(len(list((self.root / "logs" / "failed").iterdir())), 1)

    def cut(self, keep):
        """FFmpeg says all is well, but the end of the file is missing."""
        real = BatchRunner._run_ffmpeg

        def run(runner, cmd, expect, idx):
            r = real(runner, cmd, expect, idx)
            p = Path(cmd[-1])
            p.write_bytes(p.read_bytes()[:int(p.stat().st_size * keep)])
            return r
        return mock.patch.object(BatchRunner, "_run_ffmpeg", run)

    def test_output_that_is_not_complete(self):
        src = self.one()
        with self.cut(0.7):
            self.rejected(self.go().results[0], src)

    def test_empty_output(self):
        src = self.one()
        with self.cut(0):
            self.rejected(self.go().results[0], src)

    def test_check_turned_off_only_warns(self):
        self.one()
        with self.cut(0.7):
            r = self.go(verify=False, larger="keep").results[0]
        self.assertNotEqual(r.status, "成品检查失败")
        self.assertFalse(any("成品检查：通过" in e.message for e in self.log))

    def full_disk(self, only=""):
        def copyfile(a, b, **k):
            Path(b).write_bytes(Path(a).read_bytes()[:1000])
            raise OSError(errno.ENOSPC, "No space left on device")
        return mock.patch.object(pipeline.shutil, "copyfile", copyfile)

    def test_disk_full_while_copying(self):
        self.make("odd.mp4", *V, "-vf", "crop=317:179:0:0:exact=1", *X264[:4], "-pix_fmt", "yuv444p")
        self.one()
        with self.full_disk(), self.cut(0.7):
            s = self.go()
        self.assertEqual([r.status for r in s.results], ["成品检查失败", "失败"])
        self.assertEqual((self.outputs(), self.status("a.mp4"), self.status("odd.mp4")), ([], FAILED, FAILED))

    def test_disk_full_while_encoding(self):
        self.one()

        def full(runner, cmd, expect, idx):
            Path(cmd[-1]).write_bytes(b"half")
            return 1, "av_interleaved_write_frame(): No space left on device\n"
        with mock.patch.object(BatchRunner, "_run_ffmpeg", full):
            r = self.go().results[0]
        self.assertEqual((r.status, self.outputs(), self.status("a.mp4")), ("失败", [], FAILED))

    def test_logs_folder_that_cannot_hold_the_rejected_file(self):
        src = self.one()
        with self.cut(0.7), mock.patch.object(pipeline.shutil, "move", side_effect=OSError(errno.ENOSPC, "full")):
            r = self.go().results[0]
        self.assertEqual((r.status, [test_safety.sha(p) for p in self.outputs()]), ("成品检查失败", [test_safety.sha(src)]))

    def test_file_of_the_same_name_is_in_the_way(self):
        self.one()
        name = self.go(larger="keep", output_dir=self.root / "probe").results[0].out_name
        self.out.mkdir(exist_ok=True)
        (self.out / name).write_bytes(b"mine")
        r = self.go(larger="keep").results[0]
        self.assertEqual((r.output.stem, (self.out / name).read_bytes()), (Path(name).stem.replace("_N001_", "_N002_"), b"mine"))


class TestStalePrediction(test_safety.Originals, test_robust.Batch):
    def test_changed_file_is_searched_again(self):
        """Same size and same time, other content: the fingerprint is different."""
        import os
        src = self.add("a.mp4")
        t = src.stat().st_mtime_ns
        self.run_it()
        self.protect()
        r = self.compress(auto_cq=True, output_dir=self.root / "o1").results[0]
        self.assertEqual((r.q_note.startswith("使用预测结果"), len(self.encodes) > 6), (True, False))
        os.chmod(src, 0o600)
        src.write_bytes(b"Original" + src.read_bytes()[8:])
        os.utime(src, ns=(t, t))
        self.protect()
        r = self.compress(auto_cq=True, output_dir=self.root / "o2").results[0]
        self.assertTrue(r.q_note.startswith("自动"), r.q_note)
        self.assertGreater(len(self.encodes), 6)                # more than one step down (5 samples + 校验点)
        self.assert_untouched()


if __name__ == "__main__":
    unittest.main()
