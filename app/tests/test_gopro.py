"""The data track of GoPro videos (gpmd: gyroscope, GPS): kept or left out, and said so.
Run: py -3 -m unittest discover tests"""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_ffmpeg
import test_robust
import test_safety
from vidpack import cli, options, verify
from vidpack.core import pipeline


def track(tag="gpmd", **kw):
    return dict({"index": 3, "codec_type": "data", "codec_name": "bin_data", "codec_tag_string": tag,
                 "nb_frames": "5", "bit_rate": "61436"}, **kw)


class TestFakes(test_robust.Batch):
    """What is said, with fake encodes."""

    def go(self, made=(), same=True, **kw):
        """made: data tracks of the finished file. same: with the same bytes as in the original."""
        fake = pipeline.probe_file

        def probe(path, *a):
            info = fake(path, *a)
            data = [track()] if path.parent == self.src and "gopro" in path.name else \
                list(made) if path.parent != self.src else []
            info.streams = [info.video, *data]
            return info
        cmds = []

        def ffmpeg(runner, cmd, expect, idx):
            cmds.append(cmd)
            return self.fake_ffmpeg(cmd, expect, idx)

        def check(runner, it, path, *a):
            runner._check_gyro(it, probe(path, "ffprobe", None))
            return []
        def run(cmd, **kw):
            of_source = Path(cmd[cmd.index("-i") + 1]).parent == self.src
            return subprocess.CompletedProcess(cmd, 0, "MD5=1" if same or of_source else "MD5=2", "")
        with mock.patch.object(pipeline, "probe_file", probe), mock.patch.object(verify, "run", run), \
                mock.patch.object(pipeline.BatchRunner, "_run_ffmpeg", ffmpeg), \
                mock.patch.object(pipeline.BatchRunner, "_verify", check):
            r = {x.rel_source: x for x in self.compress(**kw).results}
        self.cmds = cmds
        return r

    def said(self, r):
        return [n for n in r.notes if "gpmd" in n]

    def test_kept_by_default(self):
        self.add("a.mp4")
        self.add("gopro.mp4")
        r = self.go([track()])
        self.assertEqual((self.said(r["a.mp4"]), len(self.said(r["gopro.mp4"]))), ([], 1))
        self.assertIn("已保留", self.said(r["gopro.mp4"])[0])
        self.assertEqual([("0:3" in c, "-c:d" in c) for c in self.cmds], [(False, False), (True, True)])
        self.assertFalse([m for m in self.log if "没有陀螺仪" in m or "只在原片里有" in m])

    def test_not_kept_when_chosen(self):
        self.add("gopro.mp4")
        self.add("small gopro.mp4", b"x")                          # the original itself: nothing is lost
        r = self.go(gopro_data=False)
        self.assertEqual([x.status for x in r.values()], ["成功", "比原文件大"])
        self.assertNotIn("0:3", self.cmds[0])
        self.assertTrue(any("按选项" in n and "没有陀螺仪" in n for n in r["gopro.mp4"].notes))
        self.assertFalse(any("没有陀螺仪" in n for n in r["small gopro.mp4"].notes))
        last = [m for m in self.log if "只在原片里有" in m]
        self.assertEqual((len(last), "gopro.mp4" in last[0], "small" in last[0]), (1, True, False))
        self.assertIn("没有陀螺仪", next(x["notes"] for x in self.rows() if x["source"] == "gopro.mp4"))

    def test_failure_to_keep_it_is_a_warning(self):
        self.add("gopro.mp4")
        for made, same in (([], True), ([track()], False)):
            with self.subTest(made=len(made), same=same):
                self.out = self.root / f"out{len(list(self.root.iterdir()))}"
                r = self.go(made, same)["gopro.mp4"]
                self.assertEqual((r.status, r.output.is_file()), ("成功", True))
                self.assertTrue(any("保留失败" in n and "没有陀螺仪" in n for n in r.notes), r.notes)
                self.assertTrue([m for m in self.log if "只在原片里有" in m])

    def test_option(self):
        parse = lambda *a: cli.options_from_args(cli.build_parser().parse_args(a))
        self.assertEqual((parse().gopro_data, parse("--no-gopro-data").gopro_data), (True, False))
        self.assertIn("gopro_data", options.remembered(options.defaults({})))


@unittest.skipUnless(test_ffmpeg.READY, "needs FFmpeg with libx264, libx265 and libvmaf")
class TestReal(test_ffmpeg.TestRealFFmpeg):
    def gopro(self):
        """FFmpeg makes no gpmd of its own: a subtitle track is turned into one."""
        srt = self.root / "s.srt"
        srt.write_text("".join(f"{i}\n00:00:0{i},000 --> 00:00:0{i},900\nsample {i}\n\n" for i in range(2)), encoding="utf-8")
        p = self.make("gopro.mp4", *test_ffmpeg.VIDEO, *test_ffmpeg.AUDIO, "-i", str(srt), "-map", "0", "-map", "1",
                      "-map", "2", *test_ffmpeg.X264, "-c:s", "mov_text")
        p.write_bytes(p.read_bytes().replace(b"tx3g", b"gpmd").replace(b"sbtl", b"meta"))
        return p

    def data(self, path):
        return subprocess.run([test_ffmpeg.TOOLS.ffmpeg, "-v", "error", "-i", str(path), "-map", "0:d:0", "-c", "copy",
                               "-f", "data", "-"], capture_output=True, stdin=subprocess.DEVNULL).stdout

    def test_same_bytes_in_the_output(self):
        src = self.gopro()
        want = self.data(src)
        self.assertIn(b"sample 1", want)
        before = test_safety.sha(src)
        for name, kw in (("preset", {}), ("whole-file trial used", {"auto_cq": True}), ("left out", {"gopro_data": False})):
            with self.subTest(name):
                self.out = self.root / name
                r = self.compress(larger="keep", **kw).results[0]
                self.assertIn(r.status, ("成功", "比原文件大"), r.notes)
                self.assertEqual("整片试编码" in r.q_note, "auto_cq" in kw)
                keep = "gopro_data" not in kw
                self.assertEqual(self.data(r.output), want if keep else b"")
                self.assertTrue(any(("已保留" if keep else "按选项") in n for n in r.notes), r.notes)
        self.assertEqual(test_safety.sha(src), before)


for _n in [n for n in dir(test_ffmpeg.TestRealFFmpeg) if n.startswith("test_")]:
    setattr(TestReal, _n, None)          # only its helpers are wanted

if __name__ == "__main__":
    unittest.main()
