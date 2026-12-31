"""Unit tests for the pure parts of the engine. Run: py -3 -m unittest discover tests"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from vidpack.core import classify, naming
from vidpack.core.config import load_settings
from vidpack.core.manifest import DISCARDED_LARGER, DONE, Manifest
from vidpack.core.probe import MediaInfo

SETTINGS = load_settings()


def make_info(format_tags=None, video=None, exif=None, mtime=1_700_000_000.0):
    v = {"index": 0, "codec_type": "video", "pix_fmt": "yuv420p10le",
         "avg_frame_rate": "30/1", "r_frame_rate": "30/1"}
    v.update(video or {})
    return MediaInfo(path=Path("x.mov"), size=1, mtime=mtime, mtime_ns=int(mtime * 1e9), ctime=mtime,
                     duration=10.0, format_tags=format_tags or {}, video=v, audio=[], exif=exif or {})


class TestCaptureTime(unittest.TestCase):
    def test_apple_creationdate_keeps_its_local_time(self):
        info = make_info({"com.apple.quicktime.creationdate": "2026-12-17T14:30:12+0800",
                          "creation_time": "2026-12-17T06:30:12.000000Z"})
        ct = naming.capture_time(info)
        self.assertEqual(ct.local, datetime(2026, 12, 17, 14, 30, 12))
        self.assertEqual(ct.aware.utcoffset(), timedelta(hours=8))

    def test_exif_datetimeoriginal_beats_creation_time(self):
        info = make_info({"creation_time": "2025-03-08T02:15:40.000000Z"},
                         exif={"ExifIFD:DateTimeOriginal": "2025:03:07 21:15:07",
                               "ExifIFD:OffsetTimeOriginal": "-05:00"})
        ct = naming.capture_time(info)
        self.assertEqual(ct.local, datetime(2025, 3, 7, 21, 15, 7))
        self.assertEqual(ct.aware.utcoffset(), timedelta(hours=-5))

    def test_creation_time_is_utc_converted_to_local(self):
        info = make_info({"creation_time": "2025-06-21T18:45:10.000000Z"})
        ct = naming.capture_time(info)
        expected = datetime(2025, 6, 21, 18, 45, 10, tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
        self.assertEqual(ct.local, expected)

    def test_creation_time_local_override(self):
        info = make_info({"creation_time": "2025-06-21T18:45:10.000000Z"})
        s = {"creation_time_is_local": {"codes": ["ABC"]}}
        self.assertEqual(naming.capture_time(info, "ABC", s).local, datetime(2025, 6, 21, 18, 45, 10))

    def test_invalid_dates_fall_back_to_mtime(self):
        info = make_info({"creation_time": "1904-01-01T00:00:00.000000Z"},
                         exif={"ExifIFD:DateTimeOriginal": "0000:00:00 00:00:00"})
        self.assertEqual(naming.capture_time(info).source, "文件修改时间")


class TestNames(unittest.TestCase):
    N = SETTINGS["naming"]

    def test_default_template(self):
        n = naming.render_name(self.N["template"], datetime(2026, 12, 17, 14, 30), "IPH", "HDR", self.N)
        self.assertEqual(n, "261217_143000_IPH_HDR")

    def test_omit_sdr(self):
        cfg = dict(self.N, omit_sdr=True)
        self.assertEqual(naming.render_name(cfg["template"], datetime(2026, 11, 3, 9, 15), "XT5", "SDR", cfg),
                         "261103_091500_XT5")

    def test_dedupe(self):
        taken = {"261103_0915_xt5_log", "261103_0915_xt5_log_2"}
        self.assertEqual(naming.dedupe("261103_0915_XT5_LOG", taken), "261103_0915_XT5_LOG_3")
        self.assertEqual(naming.dedupe("other", taken), "other")


class TestClassify(unittest.TestCase):
    def test_hlg(self):
        c = classify.classify(make_info(video={"color_transfer": "arib-std-b67"}), SETTINGS)
        self.assertEqual((c.type, c.base), ("HLG", "HLG"))

    def test_pq(self):
        c = classify.classify(make_info(video={"color_transfer": "smpte2084"}), SETTINGS)
        self.assertEqual((c.type, c.base), ("HDR", "HDR"))

    def test_dolby_vision_84(self):
        v = {"color_transfer": "arib-std-b67", "side_data_list": [
            {"side_data_type": "DOVI configuration record", "dv_profile": 8, "dv_bl_signal_compatibility_id": 4}]}
        c = classify.classify(make_info(video=v), SETTINGS)
        self.assertEqual((c.type, c.base, c.hdr), ("HLG", "HLG", True))

    def test_fuji_flog(self):
        c = classify.classify(make_info(exif={"FujiFilm:VideoRecordingMode": "F-log2",
                                              "IFD0:Make": "FUJIFILM", "IFD0:Model": "X-T5"}), SETTINGS)
        self.assertEqual((c.type, c.device_code), ("LOG", "XT5"))

    def test_canon_log_off_is_sdr(self):
        c = classify.classify(make_info(exif={"Canon:CanonLogVersion": "OFF"}), SETTINGS)
        self.assertEqual(c.type, "SDR")

    def test_folder_rule_and_force(self):
        s = dict(SETTINGS, type_rules=[{"pattern": "flog/*", "type": "LOG"}])
        self.assertEqual(classify.classify(make_info(), s, "FLOG/a.mov").type, "LOG")
        self.assertEqual(classify.classify(make_info(), SETTINGS, "a.mov", force_type="LOG").type, "LOG")

    def test_device_codes(self):
        iph = make_info({"com.apple.quicktime.make": "Apple", "com.apple.quicktime.model": "iPhone 16 Pro"})
        dji = make_info({"encoder": "DJI Osmo Nano"})
        unknown = make_info({"make": "Acme", "model": "Cam 1"})
        self.assertEqual(classify.device_code(iph, SETTINGS)[0], "IPH")
        self.assertEqual(classify.device_code(dji, SETTINGS)[0], "OSN")
        self.assertEqual(classify.device_code(unknown, SETTINGS)[0], "UNK")
        self.assertEqual(classify.device_code(make_info(), SETTINGS)[0], "UNK")
        self.assertEqual(classify.device_code(make_info({"encoder": "Lavf63.16.100"}), SETTINGS)[0], "UNK")

    def test_osmo_pocket_3_spellings(self):
        # The camera itself writes "OsmoPocket3" without spaces
        for encoder in ("DJI OsmoPocket3", "DJI Osmo Pocket 3"):
            self.assertEqual(classify.device_code(make_info({"encoder": encoder}), SETTINGS)[0], "OP3", encoder)


class TestSettings(unittest.TestCase):
    def test_local_file_overrides_shared(self):
        import json
        from vidpack.core.config import load_settings as load
        with tempfile.TemporaryDirectory() as d:
            shared, local = Path(d) / "settings.json", Path(d) / "settings.local.json"
            shared.write_text(json.dumps({"tools": {"ffmpeg_dir": ""}, "naming": {"omit_sdr": True}}), encoding="utf-8")
            self.assertEqual(load(base_dir=Path(d))["tools"]["ffmpeg_dir"], "")
            local.write_text(json.dumps({"tools": {"ffmpeg_dir": "X:/example/bin"},
                                         "auto_cq": {"target_low": 88}}), encoding="utf-8")
            s = load(base_dir=Path(d))
            self.assertEqual(s["tools"]["ffmpeg_dir"], "X:/example/bin")
            self.assertTrue(s["naming"]["omit_sdr"])          # untouched keys survive
            self.assertEqual(s["auto_cq"]["target_p5"], 88)   # renamed key from an older file

    def test_settings_option_layers_on_top_of_local(self):
        import json
        from vidpack.core.config import load_settings as load
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "settings.json").write_text(json.dumps({"naming": {"omit_sdr": True}}), encoding="utf-8")
            (Path(d) / "settings.local.json").write_text(json.dumps({"tools": {"ffmpeg_dir": "X:/ff"}}),
                                                         encoding="utf-8")
            extra = Path(d) / "other" / "test.json"
            extra.parent.mkdir()
            extra.write_text(json.dumps({"logs": {"dir": "X:/logs"}, "naming": {"omit_sdr": False}}), encoding="utf-8")
            s = load(extra, base_dir=Path(d))
            self.assertEqual(s["tools"]["ffmpeg_dir"], "X:/ff")      # this computer's FFmpeg is kept
            self.assertEqual(s["logs"]["dir"], "X:/logs")
            self.assertFalse(s["naming"]["omit_sdr"])                # --settings wins
            with self.assertRaises(Exception):
                load(Path(d) / "missing.json", base_dir=Path(d))


class TestDefaultPaths(unittest.TestCase):
    def test_input_output_live_in_project_folder(self):
        from vidpack.core.config import APP_DIR, PROJECT_DIR, default_paths
        self.assertEqual(APP_DIR.name, "app")
        self.assertEqual(PROJECT_DIR, APP_DIR.parent)
        i, o = default_paths(SETTINGS)
        self.assertEqual((i, o), (PROJECT_DIR / "input", PROJECT_DIR / "output"))
        i, o = default_paths({"paths": {"default_input": "X:/in", "default_output": "out2"}})
        self.assertEqual((i, o), (Path("X:/in"), PROJECT_DIR / "out2"))


class TestMenu(unittest.TestCase):
    """Menu logic only (no questionary needed): state, argv, saving, encoder availability."""

    def test_menu_choices_become_cli_options(self):
        from vidpack import cli, menu
        st = menu.load_state({"menu": {"mode": "cpu", "codec": "av1", "quality_offset": -2,
                                       "larger": "discard", "efficient": "encode", "redo_changed": True,
                                       "input": "X:/clips", "output": "X:/out"}})
        opts = cli.options_from_args(cli.build_parser().parse_args(menu.build_argv(st)))
        self.assertEqual((opts.mode, opts.codec, opts.quality_offset, opts.test_seconds), ("cpu", "av1", -2, 0))
        self.assertEqual((opts.larger, opts.efficient, opts.redo_changed), ("discard", "encode", True))
        self.assertEqual((opts.input_dir, opts.output_dir), (Path("X:/clips"), Path("X:/out")))
        default = cli.options_from_args(cli.build_parser().parse_args(menu.build_argv(menu.load_state({}))))
        self.assertEqual((default.input_dir, default.output_dir, default.larger, default.efficient),
                         (None, None, "copy", "copy"))

    def test_bad_saved_state_falls_back(self):
        from vidpack import menu
        st = menu.load_state({"menu": {"mode": "tpu", "quality_offset": 9, "test_seconds": 5, "input": 3,
                                       "larger": "maybe", "auto_lo_rel": "x"},
                              "output": {"larger": "keep"}, "skip_efficient": {"enabled": False}})
        self.assertEqual((st["mode"], st["quality_offset"], st["test_seconds"], st["input"]), ("gpu", 0, 0, ""))
        self.assertEqual((st["larger"], st["efficient"]), ("keep", "encode"))   # settings.json defaults
        self.assertEqual((st["auto_lo_rel"], st["auto_hi_rel"]), (-5, 7))
        problems = []
        menu.options.load_state({"menu": {"mode": "tpu", "quality_offset": 9, "aq": True}}, problems)
        self.assertEqual(problems, ["编码方式：保存的值 'tpu' 无效，已恢复默认（GPU（NVIDIA NVENC））",
                                    "质量：保存的值 9 无效，已恢复默认（+0）"])

    def test_unavailable_codec_is_avoided(self):
        from vidpack.app import Session
        enc = {("gpu", "hevc"): None, ("gpu", "av1"): "needs RTX 40", ("cpu", "hevc"): None, ("cpu", "av1"): None}
        s = Session({}, {"presets": {}}, tools=object(), encoders=enc, save=lambda p: None)
        st = {"mode": "gpu", "codec": "av1"}
        self.assertTrue(s.fix_codec(st))
        self.assertEqual(st, {"mode": "gpu", "codec": "hevc"})
        s._encoders = {**enc, ("gpu", "hevc"): "no NVIDIA GPU"}
        st = {"mode": "gpu", "codec": "hevc"}
        s.fix_codec(st)
        self.assertEqual(st, {"mode": "cpu", "codec": "hevc"})
        self.assertEqual(s.disabled_reason("codec", "av1", {"mode": "gpu"}), "不可用：needs RTX 40")
        self.assertIsNone(s.disabled_reason("aq", True, {"mode": "gpu"}))

    def test_schema_for_gui_is_json(self):
        import json
        from vidpack.app import Session
        from vidpack.core.config import load_presets
        enc = {(m, c): None for m in ("gpu", "cpu") for c in ("hevc", "av1")}
        s = Session({}, load_presets(), tools=object(), encoders=enc, save=lambda p: None)
        st = dict(s.defaults(), cq_mode="auto")
        sch = json.loads(json.dumps(s.schema(st)))
        self.assertEqual([g["key"] for g in sch["groups"]], ["encode", "quality", "auto", "advanced", "predict"])
        page = sch["groups"][-1]                                   # its own page, switches visible there
        self.assertTrue(page["own_page"] and all(o["visible"] for o in page["options"]))
        auto = next(g for g in sch["groups"] if g["key"] == "auto")
        self.assertEqual([o["key"] for o in auto["options"] if not o["visible"]], ["manual_cq", "measure_vmaf"])
        rng = next(o for o in auto["options"] if o["key"] == "auto_lo_rel")
        self.assertEqual(rng["choices"][0]["label"], "CQ 24")
        self.assertEqual([a["key"] for a in sch["actions"]], ["quick", "last", "test", "predict", "custom", "stats", "history"])

    def test_saving_keeps_other_local_keys(self):
        import json
        from vidpack.core.config import update_local_settings
        with tempfile.TemporaryDirectory() as d:
            shared = Path(d) / "settings.json"
            local = Path(d) / "settings.local.json"
            local.write_text(json.dumps({"tools": {"ffmpeg_dir": "X:/ff"}}), encoding="utf-8")
            update_local_settings({"menu": {"mode": "cpu"}}, shared)
            update_local_settings({"menu": {"codec": "av1"}}, shared)
            data = json.loads(local.read_text(encoding="utf-8"))
            self.assertEqual(data, {"tools": {"ffmpeg_dir": "X:/ff"}, "menu": {"mode": "cpu", "codec": "av1"}})
            self.assertEqual(load_settings(base_dir=Path(d))["menu"]["codec"], "av1")


class TestOptions(unittest.TestCase):
    """The option table is plain data and drives CLI, menu and GUI the same way."""

    def test_table_is_data_only(self):
        import json
        from vidpack import options
        json.dumps({"options": options.OPTIONS, "groups": options.GROUPS, "summary": options.SUMMARY})  # no code
        keys = set(options.BY_KEY)
        self.assertEqual(len(keys), len(options.OPTIONS))
        groups = {g["key"] for g in options.GROUPS}

        def cond_keys(x):
            if isinstance(x, dict):
                for k, v in x.items():
                    if k in ("if", "show_if"):
                        yield from (c.lstrip("!") for c in v)
                    elif k == "by":
                        yield v
                    else:
                        yield from cond_keys(v)
            elif isinstance(x, list):
                for v in x:
                    yield from cond_keys(v)
        for k in cond_keys([options.OPTIONS, options.GROUPS, options.SUMMARY]):
            self.assertIn(k, keys)
        for o in options.OPTIONS:
            self.assertTrue(o.get("group") in groups or o.get("menu") is False, o["key"])
            self.assertTrue(options.valid(o, o["default"]), o["key"])

    def test_texts_follow_mode_and_conditions(self):
        from vidpack import options
        from vidpack.core.config import load_presets
        presets = load_presets()
        st = options.defaults({})
        aq = options.BY_KEY["aq"]
        labels = lambda s: [c["label"] for c in options.choices_for(aq, s, options.context(s, presets))]
        self.assertEqual(labels(st), ["关", "开"])
        self.assertEqual(labels(dict(st, mode="cpu")), ["默认", "加强"])
        q = options.BY_KEY["quality_offset"]
        self.assertEqual(options.value_text(q, st, options.context(st, presets)),
                         "基准 CQ 29，偏移 +0 → 实际 CQ 29（4:2:2 素材 28）")
        on = dict(st, cq_mode="auto")
        self.assertTrue(options.value_text(q, on, options.context(on, presets)).endswith("（自动寻找时不用）"))
        self.assertEqual([o["key"] for o in options.menu_options("auto", st)], ["cq_mode"])
        self.assertEqual(len(options.menu_options("auto", on)), 10)          # full check on: its 3 values too
        self.assertEqual(len(options.menu_options("auto", dict(on, full_check=False))), 7)
        rng = options.BY_KEY["auto_lo_rel"]
        cpu = dict(on, mode="cpu")
        self.assertEqual(options.value_text(rng, cpu, options.context(cpu, presets)), "CRF 21")
        self.assertEqual(options.describe(st, presets), "GPU HEVC · 实际 CQ 29 · AQ 关 · 自动寻找 关")

    def test_quick_test_and_cli_aliases(self):
        from vidpack import cli, options
        from vidpack.core.config import load_presets
        st = dict(options.defaults({}), aq=True, cq_mode="auto", test_seconds=20)
        argv = options.to_argv(st, load_presets())
        self.assertNotIn("--aq", argv)
        self.assertNotIn("--cq-mode", argv)
        self.assertNotIn("--target-vmaf", argv)
        p = cli.build_parser()
        self.assertEqual(cli.options_from_args(p.parse_args(["--discard-larger"])).larger, "discard")
        self.assertEqual(cli.options_from_args(p.parse_args(["--keep-larger"])).larger, "keep")
        self.assertIsNone(cli.options_from_args(p.parse_args([])).larger)       # engine reads settings.json
        self.assertEqual(cli.options_from_args(p.parse_args(["--auto-range", "36-24"])).auto_range, (24, 36))

    def test_engine_defaults_for_larger(self):
        from vidpack.core.pipeline import larger_default
        self.assertEqual(larger_default({}), "copy")
        self.assertEqual(larger_default({"output": {"discard_larger": True}}), "discard")   # older settings
        self.assertEqual(larger_default({"output": {"larger": "keep", "discard_larger": True}}), "keep")


class TestAutoCQ(unittest.TestCase):
    """Search, sampling and learning logic with simulated VMAF curves (no FFmpeg needed)."""

    @staticmethod
    def fake(seg_curves):
        """measure(q) from made-up VMAF: seg_curves = {kind: (mean at q 24, p5 at q 24, drop per q step)}."""
        from vidpack.core.quality import SegResult, Trial
        calls = []

        def measure(q):
            calls.append(q)
            segs = [SegResult(k, float(i * 10), m - (q - 24) * d, p - (q - 24) * d, [(i * 10 + 1.0, p - 3)])
                    for i, (k, (m, p, d)) in enumerate(seg_curves.items())]
            return Trial(q, sum(x.mean for x in segs) / len(segs), min(x.low for x in segs), segments=segs)
        return measure, calls

    FIVE = {"均匀1": (99.0, 97.0, 0.8), "均匀2": (99.0, 97.0, 0.8), "均匀3": (99.5, 97.5, 0.8),
            "最复杂": (98.0, 95.0, 0.8), "最暗": (98.5, 96.0, 0.8)}

    def test_finds_largest_q_every_step_measured(self):
        from vidpack.core.quality import bisect_search
        measure, calls = self.fake(self.FIVE)   # 最复杂 decides: p5 95 - 0.8 * (q - 24) >= 90  <=>  q <= 30
        r = bisect_search(measure, 24, 36, 93, 90)
        self.assertEqual((r.q, r.reached), (30, True))
        self.assertEqual(calls, [30, 33, 31])   # 31 would do, but 33 keeps every answer within 4 trials
        self.assertEqual((r.limit.kind, r.limit_q), ("最复杂", 31))
        self.assertEqual(r.best_trial.q, 30)

    def test_one_segment_blocks_even_when_the_pool_passes(self):
        from vidpack.core.quality import Trial, bisect_search
        curves = dict(self.FIVE, 最暗=(96.0, 91.5, 0.8))   # 最暗: p5 >= 90 only up to q 25
        measure, calls = self.fake(curves)
        r = bisect_search(measure, 24, 36, 93, 90)
        self.assertEqual((r.q, r.reached), (25, True))
        self.assertEqual(r.limit.kind, "最暗")
        self.assertLess(r.limit.low, 90)
        t26 = next(t for t in r.trials if t.q == 26)
        pooled = Trial(26, t26.mean, sorted(x.low for x in t26.segments)[2])
        self.assertGreaterEqual(pooled.margin(93, 90), 0)       # averaged together it would have passed
        self.assertLess(t26.margin(93, 90), 0)                  # per segment it does not
        self.assertEqual(t26.worst(1)[0][1], min(x.worst[0][1] for x in t26.segments))

    def test_nothing_passes_falls_back_to_24_and_keeps_best_trial(self):
        from vidpack.core.quality import bisect_search
        measure, calls = self.fake(dict(self.FIVE, 最复杂=(92.0, 88.0, 0.8)))
        r = bisect_search(measure, 24, 36, 93, 90)
        self.assertEqual((r.q, r.reached), (24, False))
        self.assertIn(24, calls)                                # the bottom of the range was measured
        self.assertEqual(r.best_trial.q, 24)
        self.assertEqual((r.limit.kind, r.limit_q), ("最复杂", 24))
        self.assertLessEqual(len(calls), 4)

    def test_everything_passes_goes_to_top_of_range(self):
        from vidpack.core.quality import bisect_search
        measure, calls = self.fake({k: (100.0, 99.0, 0.1) for k in self.FIVE})
        r = bisect_search(measure, 24, 36, 93, 90)
        self.assertEqual((r.q, r.reached, r.limit), (36, True, None))
        self.assertEqual(calls, [30, 36])                       # far above the target: straight to the top

    def test_jumps_give_the_same_answer_as_trying_every_step(self):
        from vidpack.core.quality import bisect_search
        most = 0
        for best in range(23, 37):
            for drop in (0.05, 0.2, 0.4, 0.8, 1.5, 3.0):
                for bend in (0.0, 0.15):                        # bend: quality falls faster and faster
                    f = lambda q: 90 + (best + 0.5 - q) * drop - bend * max(0, q - best - 0.5) ** 2
                    measure, calls = self.fake({"整片": (99.0, 90.0, 0.0)})
                    real = lambda q: (calls.append(q), self.trial(q, 99.0, f(q)))[1]
                    r = bisect_search(real, 24, 36, 93, 90)
                    self.assertEqual((r.q, r.reached), (max(best, 24), best >= 24), (best, drop, bend, calls))
                    self.assertEqual(len(calls), len(set(calls)))
                    self.assertTrue(r.exact or drop == 3.0)     # VMAF never falls that fast from one CQ to the next
                    if 24 <= best < 36:
                        self.assertEqual(r.exact, {best, best + 1} <= set(calls))      # both neighbours really measured
                    most = max(most, len(calls))
        self.assertLessEqual(most, 4)

    @staticmethod
    def trial(q, mean, low, spots=()):
        from vidpack.core.quality import SegResult, Trial
        return Trial(q, mean, low, segments=[SegResult("整片", 0.0, mean, low, spots=list(spots))])

    def test_whole_video_with_a_bad_second_does_not_pass(self):
        from vidpack.core.quality import LowSpot, bisect_search
        # mean and percentile are fine up to 36, but above 27 one second is full of low frames
        measure = lambda q: self.trial(q, 97.0, 94.0, [LowSpot(3, 4, 0.4, 3, 24, 60)] if q > 27 else [])
        r = bisect_search(measure, 24, 36, 93, 90)
        self.assertEqual((r.q, r.reached, r.limit_q), (27, True, 28))
        self.assertTrue(r.limit.spots)

    def test_short_video_uses_the_whole_file_as_one_segment(self):
        from vidpack.core.quality import bisect_search, plan_segments
        windows = [(float(s), 100) for s in range(0, 7)]
        segs = plan_segments(windows, {}, 10.0, 4)
        self.assertEqual([(g.kind, g.start, g.length) for g in segs], [("整片", 0.0, 10.0)])
        measure, calls = self.fake({"整片": (99.0, 96.0, 0.8)})
        r = bisect_search(measure, 24, 36, 93, 90)
        self.assertEqual((r.q, r.limit.kind), (31, "整片"))

    def test_five_segments_never_overlap(self):
        from vidpack.core.quality import Look, plan_segments
        dur = 160.0
        # busiest at 77 s; dark (luma 30) from 60 to 66 s; black (luma 5) in the first and last seconds
        windows = [(float(s), 100 + (5000 if s == 77 else 0) + s % 7) for s in range(0, 157)]
        looks = {s: Look(5.0 if s < 3 or s > 157 else 30.0 if 60 <= s <= 66 else 120.0, 10.0, 2.0)
                 for s in range(161)}
        segs = plan_segments(windows, looks, dur, 4)
        kinds = {g.kind: g.start for g in segs}
        self.assertEqual(set(kinds), {"均匀1", "均匀2", "均匀3", "最复杂", "最暗"})
        self.assertEqual(kinds["最复杂"], 77.0)
        self.assertTrue(60 <= kinds["最暗"] <= 63)
        starts = sorted(kinds.values())
        self.assertTrue(all(b - a >= 4 for a, b in zip(starts, starts[1:])))
        self.assertTrue(all(0 <= s <= dur - 4 for s in starts))
        # the middle uniform segment (78 s) would overlap the busiest one (77 s): it moves on
        self.assertGreaterEqual(abs(kinds["均匀2"] - 77.0), 4)

    def test_darkest_skips_black_and_edges(self):
        from vidpack.core.quality import Look, darkest_smooth
        windows = [(float(s), 100) for s in range(0, 57)]
        # black opening; dark at 30 s; equally dark at 45 s but busy (detail, motion); constant bitrate
        looks = {s: Look(2.0 if s < 6 else 40.0 if s in (30, 45) else 110.0,
                         30.0 if s == 45 else 8.0, 20.0 if s == 45 else 3.0) for s in range(61)}
        self.assertEqual(darkest_smooth(windows, looks, 60.0, 4, 2.0), 27.0)   # first window that covers 30 s

    def test_history_window_searches_median_first_then_widens(self):
        from vidpack.core.quality import bisect_search, history_window
        self.assertEqual(history_window([30, 31, 31, 32, 29], 24, 36), (29, 33))
        self.assertIsNone(history_window([30, 31, 31, 32], 24, 36))           # fewer than 5 records
        self.assertIsNone(history_window([27, 31, 31, 32, 29], 24, 36))       # spread over 4 steps
        self.assertEqual(history_window([35, 36, 36, 36, 34], 24, 36), (34, 36))   # clipped to the range
        measure, calls = self.fake(self.FIVE)                                  # answer: 30
        r = bisect_search(measure, 24, 36, 93, 90, window=(29, 33))
        self.assertEqual((r.q, r.limit_q), (30, 31))
        self.assertEqual(calls, [31, 27, 30])
        measure, calls = self.fake({k: (99.0, 96.0, 0.6) for k in self.FIVE})  # answer 34: top of the window passes
        r = bisect_search(measure, 24, 36, 93, 90, window=(28, 32))
        self.assertEqual(r.q, 34)
        self.assertEqual(calls, [30, 34, 35])                                  # not held back by it; 34 and 35 measured
        measure, calls = self.fake(dict(self.FIVE, 最复杂=(95.0, 92.0, 0.8)))  # answer 26: the whole window fails
        r = bisect_search(measure, 24, 36, 93, 90, window=(29, 33))
        self.assertEqual((r.q, r.reached, r.limit_q), (26, True, 27))
        measure, calls = self.fake(dict(self.FIVE, 最复杂=(92.0, 88.0, 0.8)))  # nothing passes: still 24
        r = bisect_search(measure, 24, 36, 93, 90, window=(29, 33))
        self.assertEqual((r.q, r.reached), (24, False))
        self.assertIn(24, calls)

    def test_darkest_prefers_clearly_darker_and_avoids_the_busiest(self):
        from vidpack.core.quality import Look, darkest_smooth
        windows = [(float(s), 100) for s in range(0, 57)]
        # 20 s: luma 60, busy; 40 s: luma 95, perfectly still; elsewhere 120
        looks = {s: Look(60.0 if 20 <= s < 24 else 95.0 if 40 <= s < 44 else 120.0,
                         20.0 if 20 <= s < 24 else 5.0 if 40 <= s < 44 else 10.0,
                         30.0 if 20 <= s < 24 else 0.5 if 40 <= s < 44 else 5.0) for s in range(61)}
        self.assertEqual(darkest_smooth(windows, looks, 60.0, 4, 2.0), 20.0)            # darkness wins
        self.assertEqual(darkest_smooth(windows, looks, 60.0, 4, 2.0, taken=[21.0]), 40.0)   # no overlap

    FPS = 60000 / 1001

    def test_low_frame_share_counts_bad_frames_not_the_average(self):
        from vidpack.core.quality import low_frame_spots
        burst = [95.0] * 120 + [86, 86, 86, 93] * 9 + [95.0] * 120      # 0.6 s: three 86 then one 93
        spots = low_frame_spots(burst, self.FPS, 87, 0.3)
        self.assertEqual(len(spots), 1)
        self.assertAlmostEqual(spots[0].share, 27 / 60, places=3)       # 27 low frames in one second
        self.assertTrue(2.0 - 0.6 < spots[0].peak + 1 and spots[0].peak < 2.6)
        one = [95.0] * 200
        one[100] = 80.0                                                   # a single bad frame in a second
        self.assertEqual(low_frame_spots(one, self.FPS, 87, 0.3), [])
        self.assertEqual(low_frame_spots([95.0] * 300, self.FPS, 87, 0.3), [])   # nothing low: no step down
        # the window is 1 second whatever the frame rate: 25 fps, 8 low frames of 25 (32 %)
        p25 = [95.0] * 50 + [80.0] * 8 + [95.0] * 50
        self.assertEqual(len(low_frame_spots(p25, 25.0, 87, 0.3)), 1)
        self.assertEqual(low_frame_spots(p25, 25.0, 87, 0.33), [])
        # offset: segment times are source times
        self.assertAlmostEqual(low_frame_spots(burst, self.FPS, 87, 0.3, offset=100.0)[0].start,
                               100.0 + spots[0].start, places=6)

    def test_sixth_segment_stays_inside_the_video(self):
        from vidpack.core.quality import LowSpot, spot_segment
        self.assertEqual(spot_segment(LowSpot(164.9, 166.8, 0.45, 165.13, 27, 60), 297.0, 1.0), 163.63)
        self.assertEqual(spot_segment(LowSpot(0, 1.5, 0.5, 0.2, 30, 60), 297.0, 1.0), 0.0)
        self.assertEqual(spot_segment(LowSpot(295, 297, 0.5, 296.0, 30, 60), 297.0, 1.0), 293.0)

    def step_measure(self, passing_q):
        """6 segments; the 校验点 still has a low-frame spot above passing_q."""
        from vidpack.core.quality import LowSpot, SegResult, Trial
        calls = []

        def measure(q):
            calls.append(q)
            segs = [SegResult(k, 0.0, 95.0, 92.0) for k in self.FIVE]
            six = SegResult("校验点", 163.6, 94.0, 91.0)
            if passing_q is None or q > passing_q:
                six.spots = [LowSpot(165, 166, 0.4, 165, 24, 60)]
            return Trial(q, 95.0, 91.0, segments=segs + [six])
        ok = lambda t: t.passes(93, 90)
        return measure, ok, calls

    def test_check_spot_ignores_its_percentile(self):
        from vidpack.core.quality import LowSpot, SegResult, Trial
        five = [SegResult(k, 0.0, 95.0, 92.0) for k in self.FIVE]
        # cut around the worst second on purpose: p5 87.4 below 90, but no 1 s window with too many low frames
        spot = SegResult("校验点", 163.6, 95.7, 87.4)
        self.assertTrue(Trial(33, 95.0, 91.0, segments=five + [spot]).passes(93, 90))
        spot.spots = [LowSpot(165, 166, 0.35, 165, 21, 60)]                    # a trigger window: fails
        self.assertFalse(Trial(33, 95.0, 91.0, segments=five + [spot]).passes(93, 90))
        low_mean = SegResult("校验点", 163.6, 92.5, 91.0)                       # mean still counts
        self.assertFalse(Trial(33, 95.0, 91.0, segments=five + [low_mean]).passes(93, 90))
        # the five regular segments keep the full standard
        bad5 = [SegResult(k, 0.0, 95.0, 89.9 if k == "最暗" else 92.0) for k in self.FIVE]
        self.assertFalse(Trial(33, 95.0, 91.0, segments=bad5 + [SegResult("校验点", 163.6, 95.7, 87.4)]).passes(93, 90))

    def test_step_down_once(self):
        from vidpack.core.quality import step_down
        measure, ok, calls = self.step_measure(33)
        r = step_down(measure, ok, 34, 24, 2)
        self.assertEqual((r.q, r.passed, r.steps, calls), (33, True, 1, [33]))

    def test_step_down_two_steps_still_failing(self):
        from vidpack.core.quality import step_down
        measure, ok, calls = self.step_measure(None)
        r = step_down(measure, ok, 34, 24, 2)
        self.assertEqual((r.q, r.passed, r.steps, calls), (32, False, 2, [33, 32]))   # never a third step
        measure, ok, calls = self.step_measure(None)
        r = step_down(measure, ok, 25, 24, 2)                                         # range minimum stops it
        self.assertEqual((r.q, r.passed, r.steps, calls), (24, False, 1, [24]))
        r = step_down(measure, ok, 24, 24, 2)
        self.assertEqual((r.q, r.passed, r.steps), (24, False, 0))

    def test_full_check_skips_short_and_whole_file_samples(self):
        from types import SimpleNamespace
        from vidpack.core.pipeline import BatchRunner
        from vidpack.core.quality import Segment
        five = [Segment(k, 10.0 * i, 4) for i, k in enumerate(self.FIVE)]
        runner = SimpleNamespace(auto_cfg={"full_check": True, "full_min": 60.0})
        applies = lambda dur, segs, **cfg: BatchRunner.full_check_applies(
            SimpleNamespace(auto_cfg=dict(runner.auto_cfg, **cfg)), SimpleNamespace(info=SimpleNamespace(duration=dur)),
            {"segments": segs})
        self.assertTrue(applies(297.0, five))
        self.assertFalse(applies(45.0, five))                                  # under 60 s
        self.assertFalse(applies(20.0, [Segment("整片", 0.0, 20.0)], full_min=0.0))   # whole file already measured
        self.assertFalse(applies(297.0, five, full_check=False))

    def test_hdr_skips_and_short_follows_the_option(self):
        from vidpack.core.pipeline import quality_plan
        self.assertEqual(quality_plan(False, True, "HLG", "HLG", 300, 0), "hdr")
        self.assertEqual(quality_plan(False, True, "HDR", "SDR", 300, 0), "hdr")
        self.assertEqual(quality_plan(False, True, "SDR", "SDR", 5, 0), "auto")      # default 0: every length
        self.assertEqual(quality_plan(False, True, "SDR", "SDR", 5, 30), "short")
        self.assertEqual(quality_plan(False, False, "SDR", "SDR", 300, 0), "preset")
        self.assertEqual(quality_plan(True, True, "SDR", "SDR", 300, 0), "copy")

    def test_classes_and_iso(self):
        from vidpack.core.history import class_key, iso_band, read_iso, res_class
        self.assertEqual(read_iso({"ExifIFD:ISO": 0, "Canon:AutoISO": 100}), None)   # Canon video, auto ISO
        self.assertEqual(read_iso({"ExifIFD:ISO": 1250}), 1250)
        self.assertEqual([iso_band(x) for x in (None, 400, 401, 1600, 3200)],
                         ["ISO未知", "≤400", "400~1600", "400~1600", ">1600"])
        self.assertEqual((res_class(3840, 2160), res_class(1080, 1920), res_class(2688, 1512)),
                         ("2160p+", "1080p", "1440p"))
        self.assertEqual(class_key("FUJIFILM X-T5", 1250, 3840, 2160, 59.94, "SDR", "422"),
                         "FUJIFILM X-T5 | 400~1600 | 2160p+ | 60fps | SDR | 422")

    def test_history_records_and_learning(self):
        import csv as _csv
        from vidpack.core.history import MIN_CLASS_SAMPLES, History
        with tempfile.TemporaryDirectory() as d:
            h = History(Path(d) / "logs")
            ck = "CAM | ISO未知 | 2160p+ | 60fps | SDR | 420"
            for i in range(MIN_CLASS_SAMPLES - 1):
                h.add({"source": f"a{i}.mp4", "class_key": ck, "preset": "hevc-gpu", "aq": 0, "final_q": 30 + i % 2,
                       "q_source": "auto", "status": "成功", "ratio": 0.3},
                      [{"q": 29, "vmaf_mean": 96.0, "vmaf_low": 91.0, "sample_bytes": 2**20}])
            h.add({"source": "short.mp4", "class_key": ck, "preset": "hevc-gpu", "aq": 0, "final_q": 29,
                   "q_source": "short", "status": "成功", "ratio": 0.4})
            h.add({"source": "t.mp4", "class_key": ck, "preset": "hevc-gpu", "aq": 0, "final_q": 20,
                   "q_source": "auto", "status": "成功", "test_seconds": 20})            # test runs never count
            self.assertIsNone(h.start_point(ck, "hevc-gpu", False))                  # 4 searched: not yet
            h.add({"source": "a9.mp4", "class_key": ck, "preset": "hevc-gpu", "aq": 0, "final_q": 31,
                   "q_source": "auto", "status": "成功", "ratio": 0.2})
            st = h.start_point(ck, "hevc-gpu", False)
            self.assertEqual((st.files, st.searched), (6, 5))
            self.assertAlmostEqual(st.mean_q, (30 + 31 + 30 + 31 + 31) / 5)
            self.assertEqual(h.start_point(ck, "hevc-gpu", True).searched, 5)       # AQ pooled per class
            self.assertIsNone(h.start_point(ck, "av1-gpu", False))
            with open(h.csv_path, encoding="utf-8-sig", newline="") as fh:
                csv_rows = list(_csv.reader(fh))
            self.assertEqual(len(csv_rows) - 1, len(h.rows()))                         # same records in both
            self.assertIn("29:96.00/91.00/1.0MiB", csv_rows[1])
            self.assertEqual(sorted(p.name for p in h.dir.iterdir()), ["vidpack_history.csv", "vidpack_history.sqlite"])

    def test_source_bpp_and_efficient_rule(self):
        from vidpack.core.pipeline import BatchRunner, JobOptions, source_bpp
        from vidpack.core.probe import MediaInfo
        from vidpack.core.config import load_presets
        from vidpack.core.events import Reporter

        def info(codec, kbps, stream_rate=True):
            v = {"codec_name": codec, "width": 3840, "height": 2160, "avg_frame_rate": "60/1"}
            if stream_rate:
                v["bit_rate"] = str(kbps * 1000)
            return MediaInfo(Path("x"), 0, 0, 0, 0, 10.0, {}, v, [], bit_rate=kbps * 1000 + 300000)

        self.assertAlmostEqual(source_bpp(info("hevc", 24883)), 0.05, places=4)     # 24.9 Mbps 4K60
        self.assertAlmostEqual(source_bpp(info("hevc", 10000, False)), 10.3e6 / (3840 * 2160 * 60))  # container
        r = BatchRunner(JobOptions(), {"skip_efficient": {"enabled": True, "hevc_bpp": 0.05, "av1_bpp": 0.04}},
                        load_presets(), None, Reporter())
        rule = lambda i: r._efficient(i, source_bpp(i))
        self.assertIn("源已高效", rule(info("hevc", 20000)))
        self.assertEqual(rule(info("hevc", 30000)), "")
        self.assertIn("AV1", rule(info("av1", 15000)))
        self.assertEqual(rule(info("av1", 22000)), "")                              # 0.044 >= 0.04
        self.assertEqual(rule(info("h264", 5000)), "")                              # only HEVC / AV1
        r.efficient_mode = "encode"                                                  # --efficient encode
        self.assertEqual(rule(info("hevc", 5000)), "")

    def test_aq_param_append(self):
        from vidpack.core.backends import _append_param
        self.assertEqual(_append_param(["-x265-params", "keyint=1"], "-x265-params", "aq-mode=3"),
                         ["-x265-params", "keyint=1:aq-mode=3"])
        self.assertEqual(_append_param(["-c:v", "x"], "-svtav1-params", "a=1"), ["-c:v", "x", "-svtav1-params", "a=1"])

    def test_menu_aq_and_auto_args_and_quick_test(self):
        from vidpack import cli, menu
        from vidpack.core.config import load_presets
        presets = load_presets()
        st = menu.load_state({})
        st.update(aq=True, cq_mode="auto", target_mean=96.0, target_p5=91.0, auto_min_seconds=180.0, full_check=True)
        o = cli.options_from_args(cli.build_parser().parse_args(menu.build_argv(st, presets)))
        self.assertEqual((o.aq, o.auto_cq, o.target_mean, o.target_p5, o.auto_min_seconds, (o.auto_lo, o.auto_hi), o.full_check),
                         (True, True, 96.0, 91.0, 180.0, (24, 36), True))
        old = cli.options_from_args(cli.build_parser().parse_args(["--target-low", "88"]))
        self.assertEqual(old.target_p5, 88.0)          # the old flag still works
        self.assertEqual(menu.load_state({"menu": {"target_low": 89.0}})["target_p5"], 89.0)
        default = menu.load_state({})
        self.assertEqual((default["target_mean"], default["target_p5"], default["auto_min_seconds"],
                          default["full_check"]), (93.0, 90.0, 0.0, True))
        self.assertEqual((default["full_check_min_seconds"], default["low_frame_vmaf"], default["low_frame_share"]),
                         (0.0, 87.0, 0.3))
        off = cli.options_from_args(cli.build_parser().parse_args(["--no-full-check"]))
        self.assertFalse(off.full_check)
        self.assertTrue(cli.options_from_args(cli.build_parser().parse_args([])).full_check)
        st2 = dict(default, cq_mode="auto", full_check=False)
        self.assertIn("--no-full-check", menu.build_argv(st2, presets))
        st3 = dict(default, cq_mode="auto", low_frame_vmaf=89.0, low_frame_share=0.5, full_check_min_seconds=120.0)
        o = cli.options_from_args(cli.build_parser().parse_args(menu.build_argv(st3, presets)))
        self.assertEqual((o.full_check, o.low_frame_vmaf, o.low_frame_share, o.full_check_min_seconds),
                         (True, 89.0, 0.5, 120.0))
        st.update(mode="cpu", codec="av1")
        o = cli.options_from_args(cli.build_parser().parse_args(menu.build_argv(st, presets)))
        self.assertEqual((o.auto_lo, o.auto_hi), (33, 45))        # relative range follows the preset (SVT-AV1 CRF 38)
        st["test_seconds"] = 20                         # quick test: preset parameters only
        o = cli.options_from_args(cli.build_parser().parse_args(menu.build_argv(st, presets)))
        self.assertEqual((o.aq, o.auto_cq), (False, False))
        default = cli.options_from_args(cli.build_parser().parse_args([]))
        self.assertEqual((default.aq, default.auto_cq), (False, False))


class TestManifest(unittest.TestCase):
    def test_done_and_changed(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            (out / "a").mkdir()
            (out / "a" / "x.mp4").write_bytes(b"1")
            m = Manifest(out, out / "logs")
            m.record("a\\clip.mov", 100, 5, "a/x.mp4", DONE, "hevc-gpu q29")
            m2 = Manifest(out, out / "logs")  # reload from disk
            self.assertIsNotNone(m2.is_done("a/clip.mov", 100, 5, out))
            self.assertIsNone(m2.is_done("a/clip.mov", 101, 5, out))           # source changed
            self.assertIsNotNone(m2.is_done("a/clip.mov", 100, 5, out, "hevc-cpu q26"))
            self.assertIsNone(m2.is_done("a/clip.mov", 100, 5, out, "hevc-cpu q26", redo_changed=True))
            (out / "a" / "x.mp4").unlink()
            self.assertIsNone(m2.is_done("a/clip.mov", 100, 5, out))           # output deleted

    def test_discarded_counts_as_done(self):
        with tempfile.TemporaryDirectory() as d:
            m = Manifest(Path(d), Path(d) / "logs")
            m.record("b.mov", 1, 1, "b.mp4", DISCARDED_LARGER, "k")
            self.assertIsNotNone(m.is_done("b.mov", 1, 1, Path(d)))
            self.assertIn("b.mp4", list(m.reserved_outputs()))


class TestGuiPage(unittest.TestCase):
    def test_page_is_self_contained(self):
        """The window loads only its own inlined page: no external scripts, styles, frames or URLs."""
        import re
        from vidpack.gui import page_html
        html = page_html()
        self.assertIn("Content-Security-Policy", html)
        self.assertNotIn('src="app.js"', html)
        self.assertNotIn('href="app.css"', html)
        self.assertIn("vp.on", html)
        self.assertIsNone(re.search(r"(?:src|href)\s*=\s*[\"']?(?:https?:|//)", html))
        self.assertIsNone(re.search(r"@import|url\(\s*[\"']?(?:https?:|//)", html))
        self.assertNotIn("innerHTML", html)


if __name__ == "__main__":
    unittest.main()
