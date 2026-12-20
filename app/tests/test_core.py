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
        self.assertEqual(n, "261217_1430_IPH_HDR")

    def test_omit_sdr(self):
        cfg = dict(self.N, omit_sdr=True)
        self.assertEqual(naming.render_name(cfg["template"], datetime(2026, 11, 3, 9, 15), "XT5", "SDR", cfg),
                         "261103_0915_XT5")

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
        self.assertEqual((c.type, c.base), ("DV", "HLG"))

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
        self.assertEqual(classify.device_code(unknown, SETTINGS)[0], "CAM")
        self.assertEqual(classify.device_code(make_info(), SETTINGS)[0], "UNK")
        self.assertEqual(classify.device_code(make_info({"encoder": "Lavf63.16.100"}), SETTINGS)[0], "UNK")


class TestSettings(unittest.TestCase):
    def test_local_file_overrides_shared(self):
        import json
        from vidpack.core.config import load_settings as load
        with tempfile.TemporaryDirectory() as d:
            shared, local = Path(d) / "settings.json", Path(d) / "settings.local.json"
            shared.write_text(json.dumps({"tools": {"ffmpeg_dir": ""}, "naming": {"omit_sdr": True}}), encoding="utf-8")
            self.assertEqual(load(shared)["tools"]["ffmpeg_dir"], "")
            local.write_text(json.dumps({"tools": {"ffmpeg_dir": "X:/example/bin"}}), encoding="utf-8")
            s = load(shared)
            self.assertEqual(s["tools"]["ffmpeg_dir"], "X:/example/bin")
            self.assertTrue(s["naming"]["omit_sdr"])          # untouched keys survive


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
                                       "larger": "maybe", "auto_range_rel": [7, -5]},
                              "output": {"larger": "keep"}, "skip_efficient": {"enabled": False}})
        self.assertEqual((st["mode"], st["quality_offset"], st["test_seconds"], st["input"]), ("gpu", 0, 0, ""))
        self.assertEqual((st["larger"], st["efficient"]), ("keep", "encode"))   # settings.json defaults
        self.assertEqual(st["auto_range_rel"], [-5, 7])                         # saved pair is sorted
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
        st = dict(s.defaults(), auto_cq=True)
        sch = json.loads(json.dumps(s.schema(st)))
        self.assertEqual([g["key"] for g in sch["groups"]], ["encode", "quality", "auto", "advanced"])
        auto = next(g for g in sch["groups"] if g["key"] == "auto")
        self.assertTrue(all(o["visible"] for o in auto["options"]))
        rng = next(o for o in auto["options"] if o["key"] == "auto_range_rel")
        self.assertEqual(rng["choices"][0]["label"], "CQ 24～36")
        self.assertEqual([a["key"] for a in sch["actions"]], ["quick", "last", "test", "custom", "stats", "history"])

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
            self.assertEqual(load_settings(shared)["menu"]["codec"], "av1")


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
        on = dict(st, auto_cq=True)
        self.assertTrue(options.value_text(q, on, options.context(on, presets)).endswith("（自动寻找时不用）"))
        self.assertEqual([o["key"] for o in options.menu_options("auto", st)], ["auto_cq"])
        self.assertEqual(len(options.menu_options("auto", on)), 5)
        rng = options.BY_KEY["auto_range_rel"]
        cpu = dict(on, mode="cpu")
        self.assertEqual(options.value_text(rng, cpu, options.context(cpu, presets)), "CRF 21～33")
        self.assertEqual(options.describe(st, presets), "GPU HEVC · 实际 CQ 29 · AQ 关 · 自动寻找 关")

    def test_quick_test_and_cli_aliases(self):
        from vidpack import cli, options
        from vidpack.core.config import load_presets
        st = dict(options.defaults({}), aq=True, auto_cq=True, test_seconds=20)
        argv = options.to_argv(st, load_presets())
        self.assertNotIn("--aq", argv)
        self.assertNotIn("--auto-cq", argv)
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
    def curve(slope=0.8, gap=4.0, top=100.0):
        from vidpack.core.quality import Trial
        calls = []

        def measure(q):
            calls.append(q)
            mean = top - (q - 20) * slope
            return Trial(q, mean, mean - gap, size=1000 * (60 - q))
        return measure, calls

    def test_finds_largest_passing_q_within_four_trials(self):
        from vidpack.core.quality import interp_search
        measure, calls = self.curve()          # mean >= 95 (and low = mean - 4 >= 90)  <=>  q <= 26.25
        r = interp_search(measure, 24, 36, 29, 3, 95, 90, max_trials=4)
        self.assertTrue(r.reached)
        self.assertEqual(r.q, 26)
        self.assertLessEqual(len(calls), 4)
        self.assertEqual(calls, [29, 26, 27])  # start, one step down, interpolated; only a measured value is returned
        self.assertEqual([t.q for t in r.trials], calls)

    def test_none_passes_uses_range_minimum_and_keeps_best_trial(self):
        from vidpack.core.quality import interp_search
        measure, calls = self.curve(top=90)
        r = interp_search(measure, 24, 36, 29, 3, 95, 90)
        self.assertFalse(r.reached)
        self.assertEqual(r.q, 24)
        self.assertEqual(r.best_trial.q, min(calls))
        self.assertLessEqual(len(calls), 4)

    def test_everything_passes_goes_to_top_of_range(self):
        from vidpack.core.quality import interp_search
        measure, calls = self.curve(slope=0.1)
        r = interp_search(measure, 24, 36, 29, 3, 95, 90)
        self.assertEqual((r.q, r.reached), (36, True))
        self.assertLessEqual(len(calls), 4)

    def test_segments_spread_out_and_include_the_busiest(self):
        from vidpack.core.quality import pick_segments, segment_count
        windows = [(float(s), 100 + (5000 if s == 77 else 0) + s % 7) for s in range(0, 157)]
        starts = pick_segments(windows, 160.0, segment_count(160.0), 4)
        self.assertEqual(len(starts), 3)
        self.assertIn(77.0, starts)
        self.assertTrue(starts[0] < 53.4 <= starts[1] < 106.7 <= starts[2])
        self.assertEqual((segment_count(200), segment_count(600), segment_count(3600)), (3, 4, 5))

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
            self.assertIn("29:96.00/91.00/1.0MB", csv_rows[1])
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
        st.update(aq=True, auto_cq=True, target_mean=96.0, target_low=91.0, auto_min_seconds=180.0)
        o = cli.options_from_args(cli.build_parser().parse_args(menu.build_argv(st, presets)))
        self.assertEqual((o.aq, o.auto_cq, o.target_mean, o.target_low, o.auto_min_seconds, o.auto_range),
                         (True, True, 96.0, 91.0, 180.0, (24, 36)))
        st.update(mode="cpu", codec="av1")
        o = cli.options_from_args(cli.build_parser().parse_args(menu.build_argv(st, presets)))
        self.assertEqual(o.auto_range, (33, 45))        # relative range follows the preset (SVT-AV1 CRF 38)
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
            m = Manifest(out)
            m.record("a\\clip.mov", 100, 5, "a/x.mp4", DONE, "hevc-gpu q29")
            m2 = Manifest(out)  # reload from disk
            self.assertIsNotNone(m2.is_done("a/clip.mov", 100, 5, out))
            self.assertIsNone(m2.is_done("a/clip.mov", 101, 5, out))           # source changed
            self.assertIsNotNone(m2.is_done("a/clip.mov", 100, 5, out, "hevc-cpu q26"))
            self.assertIsNone(m2.is_done("a/clip.mov", 100, 5, out, "hevc-cpu q26", redo_changed=True))
            (out / "a" / "x.mp4").unlink()
            self.assertIsNone(m2.is_done("a/clip.mov", 100, 5, out))           # output deleted

    def test_discarded_counts_as_done(self):
        with tempfile.TemporaryDirectory() as d:
            m = Manifest(Path(d))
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
