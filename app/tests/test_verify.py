"""The check of finished files: its rules, and what happens to a file that does not pass.
Run: py -3 -m unittest discover tests"""
import copy
import os
import unittest
from pathlib import Path
from unittest import mock

import test_robust
from vidpack import verify
from vidpack.core import pipeline
from vidpack.core.config import load_settings
from vidpack.core.manifest import CHECK_FAILED, FAILED
from vidpack.core.probe import MediaInfo
from vidpack.verify import Decoded, Track

COLOUR = {"color_primaries": "bt2020", "color_transfer": "smpte2084", "color_space": "bt2020nc", "color_range": "tv"}
TURNED = {"side_data_type": "Display Matrix", "rotation": -90}
HDR10 = [{"side_data_type": "Mastering display metadata"}, {"side_data_type": "Content light level metadata"}]
AUDIO = {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2, "sample_rate": "48000"}


def info(streams=(), audio=(AUDIO,), **video):
    v = dict({"index": 0, "codec_type": "video", "codec_name": "hevc", "pix_fmt": "yuv420p10le", "width": 1920,
              "height": 1080, "avg_frame_rate": "30/1", "r_frame_rate": "30/1", "side_data_list": [TURNED]},
             **COLOUR, **video) if "side_data_list" not in video else \
        dict({"index": 0, "codec_type": "video", "codec_name": "hevc", "pix_fmt": "yuv420p10le", "width": 1920,
              "height": 1080, "avg_frame_rate": "30/1", "r_frame_rate": "30/1"}, **{**COLOUR, **video})
    return MediaInfo(path=Path("a.mov"), size=1, mtime=0, mtime_ns=0, ctime=0, duration=10.0, format_tags={}, video=v,
                     audio=list(audio), streams=[v, *audio, *streams])


class TestRules(unittest.TestCase):
    def problems(self, src=None, subtitles=0, **out):
        src = src or info()
        return " ".join(verify.header_problems(src, out.pop("out", None) or info(**out), src.audio, subtitles))

    def test_header(self):
        self.assertEqual(self.problems(), "")
        for want, kw in {
                "分辨率": dict(width=1918), "位深": dict(pix_fmt="yuv420p"), "旋转": dict(side_data_list=[]),
                "音轨数量": dict(audio=[]), "声道数": dict(audio=[dict(AUDIO, channels=1)]),
                "字幕轨数量": dict(streams=[{"codec_type": "subtitle"}]), "2 条视频轨": dict(streams=[{"codec_type": "video"}]),   # a second real one, not a cover
                }.items():
            with self.subTest(want):
                self.assertIn(want, self.problems(**kw))
        for key, want in (("color_primaries", "色域"), ("color_transfer", "传递函数"), ("color_space", "矩阵"),
                          ("color_range", "范围")):
            out = info()
            out.video[key] = "unknown"
            self.assertIn(want, self.problems(out=out))

    def test_cover_picture_is_not_a_second_video(self):
        cover = {"codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}}
        self.assertEqual(self.problems(streams=[cover]), "")

    def test_range_that_the_original_does_not_state_is_limited(self):
        src, out = info(), info()
        del src.video["color_range"]
        self.assertEqual(self.problems(src, out=out), "")
        out.video["color_range"] = "pc"
        self.assertIn("范围", self.problems(src, out=out))

    def test_hdr10_and_timecode(self):
        src = info(streams=[{"codec_type": "data", "codec_tag_string": "tmcd"}], side_data_list=[TURNED, *HDR10])
        text = self.problems(src)
        for want in ("母版", "MaxCLL", "时间码"):
            self.assertIn(want, text)
        self.assertEqual(self.problems(src, out=copy.deepcopy(src)), "")

    def decoded(self, frames=300, length=10.0, a_start=0.0, a_end=10.0, errors=()):
        return Decoded(Track(frames, 0.0, length), [Track(400, a_start, a_end)], list(errors))

    def test_decoded(self):
        a, cfr, vfr = self.decoded(), info(), info(r_frame_rate="60/1")
        def text(b, src=cfr):
            return " ".join(verify.decoded_problems(src, a, b))
        self.assertEqual(text(self.decoded()), "")
        self.assertEqual(text(self.decoded(length=10.09, a_end=9.91)), "")
        self.assertIn("帧数", text(self.decoded(frames=299)))
        self.assertEqual(text(self.decoded(frames=299), vfr), "")
        self.assertIn("帧数", text(self.decoded(frames=298), vfr))
        self.assertIn("时长", text(self.decoded(length=9.8)))
        self.assertIn("音轨 1 时长", text(self.decoded(a_end=9.8)))
        self.assertIn("错开", text(self.decoded(a_start=0.2, a_end=10.2)))
        self.assertIn("解码出错 2 处：bad", text(self.decoded(errors=["bad", "worse"])))

    def test_slow_video_may_differ_by_one_frame_time(self):
        a, b = Decoded(Track(20, 0, 10.0), []), Decoded(Track(20, 0, 10.4), [])
        self.assertEqual(verify.decoded_problems(info(avg_frame_rate="2/1", r_frame_rate="2/1"), a, b), [])

    def test_streams(self):
        drop = load_settings()["streams"]["drop"]
        s = lambda kind, codec="", tag="", **kw: dict(index=5, codec_type=kind, codec_name=codec, codec_tag_string=tag, **kw)
        cover = s("video", "mjpeg", "[0][0][0][0]", disposition={"attached_pic": 1})
        second = s("video", "h264", "avc1", avg_frame_rate="30/1")

        def plan(*streams, drop=drop):
            dropped, subs, bad = verify.stream_plan(info(streams=streams), drop)
            return len(dropped), len(subs), len(bad)
        self.assertEqual(plan(s("data", "", "djmd"), s("data", "", "dbgi"), cover, s("data", "", "tmcd")), (3, 0, 0))
        self.assertEqual(plan(cover, drop=[]), (0, 0, 1))
        self.assertEqual(plan(s("subtitle", "subrip"), s("subtitle", "mov_text", "tx3g")), (0, 2, 0))
        self.assertEqual(plan(s("subtitle", "hdmv_pgs_subtitle")), (0, 0, 1))
        self.assertEqual(plan(second), (0, 0, 1))
        self.assertEqual(plan(s("data", "", "gpmd")), (0, 0, 1))

    def test_trimmed_original_is_not_damaged(self):
        """Trimmed without re-encoding: the header counts frames that are hidden, all of them are there."""
        i = info(audio=[], nb_frames="300", duration="8.0")
        d = Decoded(Track(240, 0, 8.0), [])
        count = lambda shown, there: lambda ffprobe, path, index, extra=(): there if extra else shown
        for shown, there, ok in ((240, 300, True), (240, 290, False), (250, 300, False)):
            with mock.patch.object(verify, "_packets", count(shown, there)):
                self.assertEqual(verify.source_problems(i, [], d, "") == [], ok)


    def test_errors_count_even_when_no_frame_is_missing(self):
        lines = "[null @ 0x1] Application provided invalid, non monotonically increasing dts\n" \
                "[h264 @ 0x2] error while decoding MB 6 4\n\n"
        self.assertEqual(verify._errors(lines), ["error while decoding MB 6 4"])
        d = Decoded(Track(300, 0, 10.0), [], ["bad"])
        self.assertIn("解码出错 1 处", verify.source_problems(info(audio=[], nb_frames="300", duration="10"), [], d, "")[0])

    def test_length_when_only_the_container_states_it(self):
        i = info(audio=[])
        self.assertEqual(verify.source_problems(i, [], Decoded(Track(299, 0, 9.95), []), ""), [])
        self.assertEqual(len(verify.source_problems(i, [], Decoded(Track(270, 0, 9.0), []), "")), 1)

    def test_the_cpu_has_the_last_word(self):
        good, bad = self.decoded(), self.decoded(frames=299, errors=["x"])
        i = info()
        for gpu, cpu, ok, used in ((good, bad, True, 1), (bad, good, True, 2), (bad, bad, False, 2)):
            calls = []

            def decode(ffmpeg, path, i_, audio, on_gpu, cancel=None):
                calls.append(on_gpu)
                return copy.deepcopy(gpu if on_gpu else cpu)
            with mock.patch.object(verify, "decode", decode), mock.patch.object(verify, "has_nvdec", lambda f: True):
                self.assertEqual((verify.check_output("", i, good, i)[1] == [], len(calls)), (ok, used))
                i.video["codec_name"], calls[:] = "h264", []     # the card hides damaged H.264
                verify.check_output("", i, good, i)
                self.assertEqual(calls, [False])
                i.video["codec_name"] = "hevc"


class TestRejected(test_robust.Batch):
    """What happens to an output that does not pass."""

    def bad(self, *problems):
        p = mock.patch.object(pipeline.BatchRunner, "_verify", lambda *a: list(problems))
        p.start()
        self.addCleanup(p.stop)

    def failed(self):
        d = self.logs / "failed"
        return list(d.iterdir()) if d.exists() else []

    def test_original_is_copied_instead(self):
        src = self.add("a.mov")
        self.bad("帧数不一致")
        for larger in ("copy", "keep"):
            with self.subTest(larger):
                self.out = self.root / larger
                s = self.compress(larger=larger)
                r = s.results[0]
                self.assertEqual((r.status, r.output.suffix), ("成品检查失败", ".mov"))
                self.assertEqual(r.output.read_bytes(), src.read_bytes())
                self.assertEqual(len(list(self.out.iterdir())), 2)           # the copy and the record
                e = self.entries()["a.mov"]
                self.assertEqual((e["status"], e["reason"]), (CHECK_FAILED, "帧数不一致"))
                self.assertEqual(self.rows()[-1]["status"], "成品检查失败")
                self.assertIn("帧数不一致", self.rows()[-1]["notes"])
                self.assertTrue(any(m.startswith("！！a.mov") and "帧数不一致" in m for m in self.log))
                self.assertTrue(any("占用" in m for m in self.log))
                self.assertEqual(self.compress(larger=larger).results[0].status, "跳过")   # no second copy
        self.assertEqual([p.stat().st_size for p in self.failed()], [600_000])      # the latest one only

    def test_no_output_with_discard_and_tried_again(self):
        self.add("a.mp4")
        self.bad("x")
        for _ in range(2):
            r = self.compress(larger="discard").results[0]
            self.assertEqual((r.status, r.output, self.mp4s()), ("成品检查失败", None, []))
            self.assertEqual(self.entries()["a.mp4"]["status"], FAILED)
        self.assertEqual(len(self.failed()), 1)

    def test_one_rejected_file_per_original(self):
        self.two()
        self.bad("x")
        self.compress()
        self.assertEqual(len(self.failed()), 2)
        os.utime(self.src / "a.mp4", (1.6e9, 1.6e9))              # another date: another output name
        self.compress()
        self.assertEqual(len(self.failed()), 2)

    def test_rejected_step_down_keeps_the_first_output(self):
        self.add("a.mp4")
        answers = [[], ["bad"]]
        with mock.patch.object(pipeline.BatchRunner, "_verify", lambda *a: answers.pop(0)):
            r = self.compress(auto_cq=True).results[0]
        self.assertEqual((r.status, r.quality, r.output.is_file(), len(self.failed())),
                         ("成功", test_robust.test_predict.BEST, True, 1))

    def test_odd_size_is_copied(self):
        real = self.fake_probe

        def probe(path, *a):
            i = real(path, *a)
            i.video["width"] = 1919
            return i
        src = self.add("a.mov")
        with mock.patch.object(pipeline, "probe_file", probe):
            r = self.compress(efficient="encode").results[0]
            self.assertEqual((r.status, r.q_note, self.full_encodes), ("成功", "宽高是奇数，未重压", 0))
            self.assertIn("1919x1080", " ".join(r.notes))
            self.assertEqual(r.output.read_bytes(), src.read_bytes())
            self.assertEqual(self.compress(test_seconds=20).results[0].status, "跳过")

    def test_stream_that_would_be_lost(self):
        real = self.fake_probe

        def probe(path, *a):
            i = real(path, *a)
            i.streams = [i.video, {"index": 1, "codec_type": "video", "codec_name": "h264", "avg_frame_rate": "30/1"}]
            return i
        self.add("a.mp4")
        with mock.patch.object(pipeline, "probe_file", probe):
            r = self.compress().results[0]
        self.assertEqual((r.status, self.full_encodes), ("成品检查失败", 0))
        self.assertIn("第二条视频轨", " ".join(r.notes))


if __name__ == "__main__":
    unittest.main()
