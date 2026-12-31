"""Prediction runs, with fake encodes and scores. Run: py -3 -m unittest discover tests"""
import csv
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from vidpack.core import pipeline, predict, quality
from vidpack.core.config import load_presets, load_settings
from vidpack.core.events import CancelToken, Reporter
from vidpack.core.history import History
from vidpack.core.identity import AUTO_KEYS, fingerprint, settings_hash
from vidpack.core.pipeline import JobOptions
from vidpack.core.predict import make_runner
from vidpack.core.probe import MediaInfo
from vidpack.core.tools import Cancelled

KINDS = ["均匀1", "均匀2", "均匀3", "最复杂", "最暗"]
BEST = 34                     # the highest CQ the fake samples pass at


def seg_bytes(q):
    return 1000 * (40 - q)


class TestPredict(unittest.TestCase):
    def setUp(self):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        self.root = Path(box.name)
        self.src, self.out, self.logs, self.tmp = (self.root / n for n in ("in", "out", "logs", "tmp"))
        self.src.mkdir()
        self.tmp.mkdir()
        self.settings = dict(load_settings(), logs={"dir": str(self.logs)})
        self.presets = load_presets()
        self.duration = 300.0
        self.encodes = []             # q of every sample encode
        self.full_encodes = 0
        self.ffmpeg_version = "9.1"
        self.on_encode = None
        self.burst = 0
        self.log = []
        for target, name, new in [
                (tempfile, "tempdir", str(self.tmp)),
                (pipeline, "probe_file", self.fake_probe), (pipeline, "run_tool", self.fake_run),
                (pipeline, "gpu_info", lambda: ("gpu", "1")),
                (pipeline.backends, "select_backend", lambda *a: (SimpleNamespace(label="NVENC"), "hevc-gpu")),
                (pipeline.BatchRunner, "_run_ffmpeg", self.fake_ffmpeg),
                (pipeline.BatchRunner, "_verify", lambda *a: []),
                (pipeline.BatchRunner, "_check_source", lambda *a: None),
                (quality, "vmaf", self.fake_vmaf), (quality, "vmaf_mode", lambda f: "fake"),
                (quality, "complexity_windows", lambda *a, **k: []),
                (quality, "look_per_second", lambda *a, **k: {}),
                (quality, "plan_segments", self.fake_segments)]:
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)

    # ---- fakes
    def fake_probe(self, path, ffprobe, et):
        st = path.stat()
        v = {"index": 0, "codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p", "width": 1920,
             "height": 1080, "avg_frame_rate": "30/1", "r_frame_rate": "30/1", "bit_rate": "50000000"}
        if "hlg" in path.name:
            v.update(color_transfer="arib-std-b67", color_primaries="bt2020", pix_fmt="yuv420p10le")
        if "eff" in path.name:
            v.update(codec_name="hevc", bit_rate="1000000")
        return MediaInfo(path=path, size=st.st_size, mtime=st.st_mtime, mtime_ns=st.st_mtime_ns, ctime=st.st_mtime,
                         duration=self.duration, format_tags={}, video=v, audio=[], exif={})

    def fake_segments(self, windows, looks, duration, win):
        if quality.whole_only(duration, win):
            return [quality.Segment("整片", 0.0, duration)]
        return [quality.Segment(k, 10.0 + 20 * i, win) for i, k in enumerate(KINDS)]

    def fake_run(self, cmd, cancel=None, **kw):
        q = int(Path(cmd[-1]).name.split("_")[0][1:])
        self.encodes.append(q)
        Path(cmd[-1]).write_bytes(b"x" * seg_bytes(q))
        if self.on_encode:
            self.on_encode(len(self.encodes))
        return SimpleNamespace(returncode=0, stderr="")

    def fake_ffmpeg(self, cmd, expect, idx):
        self.full_encodes += 1
        Path(cmd[-1]).write_bytes(b"x" * 600_000)
        return 0, ""

    def fake_vmaf(self, ffmpeg, dist, ref, work, tag="", **kw):
        if self.burst and tag != "full":      # one bad second at 5 s of a short video, above CQ `burst`
            q = int(tag.split("_")[0][1:])
            return quality.VmafResult([95.0] * 150 + [80.0 if q > self.burst else 95.0] * 10 + [95.0] * 140)
        if tag == "full":             # too many low frames at 2:00
            frames = [95.0] * 3600 + [80.0] * 20 + [95.0] * 5380
        else:
            q = int(tag.split("_")[0][1:])
            frames = [95.0 if q <= BEST else 92.0] * 120
        return quality.VmafResult(frames)

    # ---- helpers
    def add(self, name, content=b"original"):
        p = self.src / name
        p.write_bytes(content * 100_000)
        return p

    def run_it(self, plan_only=False, **opts):
        self.encodes.clear()
        self.full_encodes = 0
        self.log.clear()
        opts = dict(dict(predict_only=True, auto_cq=True), **opts)
        tools = SimpleNamespace(ffmpeg="ffmpeg", ffprobe="ffprobe", exiftool=None, ffmpeg_version=self.ffmpeg_version)
        self.cancel = CancelToken()
        rep = Reporter(lambda e: self.log.append(getattr(e, "message", "")))
        opts = dict(dict(input_dir=self.src, output_dir=self.out), **opts)
        self.runner = make_runner(JobOptions(**opts), self.settings,
                                  self.presets, tools, rep, self.cancel)
        return self.runner.plan() if plan_only else self.runner.run()

    def rows(self):
        return History(self.logs).rows()

    # ---- tests
    def test_writes_no_output_and_leaves_no_temporary_files(self):
        src = self.add("a.mp4")
        before = (src.read_bytes(), src.stat().st_mtime_ns)
        for exact in (False, True):
            s = self.run_it(exact_predict=exact, force_predict=True)
            self.assertEqual(s.results[0].status, "成功", s.results[0].notes)
            self.assertFalse(self.out.exists())                      # not even the folder
            self.assertEqual(list(self.tmp.iterdir()), [])
        self.assertEqual((src.read_bytes(), src.stat().st_mtime_ns), before)

    def test_default_and_exact(self):
        self.add("a.mp4")
        r = self.run_it().results[0]
        self.assertEqual((r.quality, self.full_encodes), (34, 0))
        self.assertIn(predict.LONG_NOTE, r.notes)
        self.assertEqual(r.out_size, round(seg_bytes(34) * 5 / 20 * 300))       # samples' bit rate x duration
        r = self.run_it(exact_predict=True).results[0]
        self.assertEqual((r.quality, self.full_encodes), (33, 1))               # one step down, no second encode
        self.assertEqual(set(self.encodes), {33})            # the search is taken over: only the step down is new
        self.assertEqual(r.out_size, round(600_000 * seg_bytes(33) / seg_bytes(34)))
        self.assertNotIn(predict.LONG_NOTE, r.notes)
        modes = [(x["record_type"], x["predict_mode"], x["final_q"], x["q_source"]) for x in self.rows()]
        self.assertEqual(modes, [("预测", "默认", 34, "auto"), ("预测", "精确", 33, "auto")])

    def test_record_and_table(self):
        self.add("a.mp4")
        s = self.run_it()
        r = self.rows()[0]
        self.assertEqual((r["record_type"], r["final_q"], r["est_bytes"], r["out_bytes"], r["ffmpeg_version"]),
                         ("预测", 34, s.results[0].out_size, None, "9.1"))
        self.assertEqual((len(r["fingerprint"]), len(r["settings_hash"])), (64, 64))
        self.assertIn("CQ 35", r["limit_segment"])
        trials = History(self.logs).trials_of(r["id"])
        self.assertEqual({t["q"] for t in trials} >= {34, 35}, True)
        self.assertEqual([g["kind"] for g in trials[0]["segments"]], KINDS)
        self.assertEqual(s.report.parent, self.logs / "predictions")
        with open(s.report, encoding="utf-8-sig", newline="") as fh:
            table = list(csv.reader(fh))
        self.assertEqual(table[0], predict.HEADS)
        self.assertEqual((table[1][0], table[1][4]), ("a.mp4", "34"))

    def test_same_file_and_settings_take_over_the_earlier_prediction(self):
        self.add("a.mp4")
        first = self.run_it().results[0]
        again = self.run_it().results[0]
        self.assertEqual((again.quality, again.out_size, self.encodes), (34, first.out_size, []))
        self.assertTrue(again.q_note.startswith("沿用上次预测"))
        self.assertEqual(len(self.rows()), 1)                                   # nothing measured, no new record
        self.run_it(force_predict=True)
        self.assertTrue(self.encodes)
        self.assertEqual(len(self.rows()), 2)

    def test_compression_uses_the_prediction_and_still_checks(self):
        self.add("a.mp4")
        self.run_it()
        s = self.run_it(predict_only=False)
        self.assertEqual(set(self.encodes), {33})                               # only the step-down, no search
        self.assertEqual((s.results[0].quality, self.full_encodes), (33, 2))    # checked, stepped down, re-encoded
        r = self.rows()[-1]
        self.assertEqual((r["record_type"], r["q_source"], r["check_q_before"], r["final_q"]),
                         ("压缩", "predicted", 34, 33))
        self.assertIn("使用预测结果", r["notes"])
        self.assertTrue(s.results[0].output.exists())

    def test_any_change_searches_again(self):
        src = self.add("a.mp4")
        self.run_it()
        for change in ({"target_p5": 91.0}, {"auto_range": (28, 36)}, {"low_frame_share": 0.5}, {"full_check": False}):
            self.run_it(predict_only=False, redo_changed=True, dry_run=True, **change)
            self.assertFalse(any("使用预测结果" in x for x in self.log), change)
        self.run_it(predict_only=False, dry_run=True)
        self.assertTrue(any("使用预测结果" in x for x in self.log))
        for same in ({"larger": "keep"}, {"efficient": "encode"}, {"quality_offset": 2}, {"auto_min_seconds": 5.0}):
            self.run_it(predict_only=False, dry_run=True, **same)               # no influence on the CQ choice
            self.assertTrue(any("使用预测结果" in x for x in self.log), same)
        self.ffmpeg_version = "9.2"
        self.run_it()
        self.assertTrue(self.encodes)
        self.ffmpeg_version = "9.1"
        self.run_it()
        self.assertEqual(self.encodes, [])
        os.utime(src, ns=(1, 1_700_000_000_000_000_000))                        # the file itself changed
        self.run_it()
        self.assertTrue(self.encodes)

    def test_fingerprint(self):
        p = self.add("a.mp4", b"abcdefgh" * 4)                                  # 3.2 MB
        size, base = p.stat().st_size, fingerprint(p, p.stat().st_size, 5)
        self.assertEqual(fingerprint(p, size, 5), base)
        self.assertNotEqual(fingerprint(p, size, 6), base)
        for at in (10, size - 10):
            data = bytearray(p.read_bytes())
            data[at] ^= 1
            q = self.src / "b.mp4"
            q.write_bytes(data)
            self.assertNotEqual(fingerprint(q, size, 5), base)
        self.assertIsNone(fingerprint(self.src / "missing.mp4", 1, 1))

    def test_every_hashed_setting_matters(self):
        cfg = {k: 1 for k in AUTO_KEYS}
        base = settings_hash("p", ["-cq", "{q}"], 2, None, cfg)
        for k in AUTO_KEYS:
            self.assertNotEqual(settings_hash("p", ["-cq", "{q}"], 2, None, dict(cfg, **{k: 2})), base, k)
        self.assertNotEqual(settings_hash("p", ["-cq", "{q}", "-x"], 2, None, cfg), base)
        self.assertEqual(settings_hash("p", ["-cq", "{q}"], 2, None, dict(cfg, eye_below=3, min_seconds=9)), base)

    def test_hdr_and_efficient_files_are_not_searched(self):
        self.add("hlg.mp4")
        self.add("eff.mp4")
        s = self.run_it()
        by = {r.rel_source: r for r in s.results}
        self.assertEqual(self.encodes, [])
        self.assertEqual((by["hlg.mp4"].status, by["hlg.mp4"].q_note), ("跳过", "HDR 不预测"))
        self.assertEqual(by["hlg.mp4"].quality, self.presets["presets"]["hevc-gpu"]["quality"])
        self.assertEqual((by["eff.mp4"].status, by["eff.mp4"].q_note, by["eff.mp4"].quality), ("跳过", "会被跳过", None))
        self.assertFalse(self.out.exists())
        self.assertEqual({r["record_type"] for r in self.rows()}, {"预测"})

    def test_stopping_leaves_no_record_and_no_temporary_files(self):
        self.add("a.mp4")
        self.add("b.mp4", b"other")

        def stop(n):
            if n == 25:                       # the first file is done (4 trials of 5 samples), the second is not
                self.cancel.cancel()
                raise Cancelled()
        self.on_encode = stop
        s = self.run_it()
        self.assertTrue(s.cancelled)
        self.assertEqual([r["source"] for r in self.rows()], ["a.mp4"])
        self.assertEqual([r.rel_source for r in s.results], ["a.mp4"])
        self.assertEqual(list(self.tmp.iterdir()), [])
        self.assertFalse(self.out.exists())

    def test_stopping_during_the_exact_check_leaves_no_record(self):
        self.add("a.mp4")
        real = self.fake_vmaf

        def stop_in_full(*a, tag="", **kw):
            if tag == "full":
                self.cancel.cancel()
                raise Cancelled()
            return real(*a, tag=tag, **kw)
        with mock.patch.object(quality, "vmaf", stop_in_full):
            s = self.run_it(exact_predict=True)
        self.assertTrue(s.cancelled)
        self.assertEqual((self.rows(), list(self.tmp.iterdir())), ([], []))

    def test_a_failure_leaves_no_record(self):
        self.add("a.mp4")

        def boom(n):
            raise RuntimeError("boom")
        self.on_encode = boom
        s = self.run_it()
        self.assertEqual((s.results[0].status, self.rows(), list(self.tmp.iterdir())), ("失败", [], []))

    def test_short_files_need_no_exact_run(self):
        self.duration = 10.0
        self.add("a.mp4")
        r = self.run_it(exact_predict=True).results[0]
        self.assertEqual((r.quality, r.out_size, self.full_encodes), (34, seg_bytes(34), 0))   # whole file = real size
        self.assertNotIn(predict.LONG_NOTE, r.notes)

    def test_bad_second_in_a_short_video_lowers_the_cq(self):
        self.duration, self.burst = 10.0, 30          # 10 of 300 frames: the 5th percentile does not see them
        self.add("a.mp4")
        r = self.run_it().results[0]
        self.assertEqual((r.quality, r.status), (30, "成功"))
        self.assertIn("1 秒内", r.limit)              # the reason is named
        r = self.run_it(full_check=False, force_predict=True).results[0]
        self.assertEqual(r.quality, 36)               # rule turned off

    def test_videos_under_a_minute_get_the_whole_file_check(self):
        self.duration = 40.0
        self.add("a.mp4")
        r = self.run_it(predict_only=False).results[0]
        self.assertEqual((r.quality, self.full_encodes), (33, 2))      # stepped down once, encoded again

    def test_time_shown_includes_the_search(self):
        self.duration = 10.0
        self.add("a.mp4")
        real = pipeline.BatchRunner._search_q
        slow = lambda *a, **k: (lambda r: (r[0], r[1], 90.0, r[3]))(real(*a, **k))
        with mock.patch.object(pipeline.BatchRunner, "_search_q", slow):
            self.run_it(predict_only=False)
        self.assertTrue(any("完成，用时" in m and "寻找 00:01:30" in m for m in self.log), self.log)
        self.log.clear()
        self.run_it(predict_only=False, auto_cq=False, output_dir=self.root / "out2")
        self.assertTrue(any("完成，用时" in m for m in self.log))
        self.assertFalse(any("寻找 " in m for m in self.log if "完成，用时" in m))

    def test_history_kinds_stay_apart_and_a_file_counts_once(self):
        self.add("a.mp4")
        self.run_it()
        self.run_it(force_predict=True)
        h = History(self.logs)
        self.assertEqual(h.class_stats(), [])                                    # predictions are no compressions
        self.assertEqual(list(h.chosen_qs(93.0, 90.0).values()), [[34]])         # same file twice: once
        self.run_it(predict_only=False, full_check=True)
        self.assertEqual(list(h.chosen_qs(93.0, 90.0).values()), [[34]])         # took the prediction over: not again
        self.assertEqual(h.class_stats()[0].files, 1)
        from vidpack.app import Session
        s = Session(self.settings, self.presets, tools=object(), encoders={}, save=lambda p: None)
        count = lambda kind: len(s.history_table(30, kind)["rows"])
        self.assertEqual((count("all"), count("预测"), count("压缩")), (3, 2, 1))

    def test_sizes_are_shown_in_mib(self):
        from vidpack import gui
        self.assertEqual(pipeline._fmt_mb(340_110_361), "324.4 MiB")
        self.assertEqual(gui._mb(340_110_361), "324.4 MiB")
        self.assertEqual((pipeline._fmt_gb(2**20), pipeline._fmt_gb(3 * 2**30)), ("1.0 MiB", "3.00 GiB"))

    def test_audio_is_part_of_the_estimate(self):
        self.assertEqual(predict.parse_bitrate("320k"), 320_000)
        self.assertEqual(predict.track_bitrate({"codec_name": "aac", "bit_rate": "256000"}), 256_000)
        self.assertEqual(predict.track_bitrate({"codec_name": "pcm_s16be", "sample_rate": "48000", "channels": 2,
                                                "bits_per_sample": 16}), 1_536_000)

    def test_menu_arguments(self):
        from vidpack import cli, options
        from vidpack.app import Session
        s = Session(self.settings, self.presets, tools=object(), encoders={}, save=lambda p: None)
        st = dict(options.defaults(self.settings), exact_predict=True, target_p5=91.0)
        opts = lambda state: cli.options_from_args(cli.build_parser().parse_args(options.to_argv(state, self.presets)))
        o = opts(s.run_state("predict", st))
        self.assertEqual((o.predict_only, o.exact_predict, o.force_predict, o.auto_cq, o.target_p5),
                         (True, True, False, True, 91.0))
        self.assertFalse(opts(s.run_state("last", st)).predict_only)             # a compression never predicts
        kept = options.remembered(dict(st, force_predict=True, predict_only=True))
        self.assertIn("exact_predict", kept)
        self.assertFalse({"force_predict", "predict_only"} & set(kept))


if __name__ == "__main__":
    unittest.main()
