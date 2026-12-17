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
        st = menu.load_state({"menu": {"mode": "cpu", "codec": "av1", "quality_offset": -2, "test_seconds": 20,
                                       "discard_larger": True, "redo_changed": True,
                                       "input": "X:/clips", "output": "X:/out"}})
        opts = cli.options_from_args(cli.build_parser().parse_args(menu.build_argv(st)))
        self.assertEqual((opts.mode, opts.codec, opts.quality_offset, opts.test_seconds),
                         ("cpu", "av1", -2, 20))
        self.assertEqual((opts.discard_larger, opts.redo_changed), (True, True))
        self.assertEqual((opts.input_dir, opts.output_dir), (Path("X:/clips"), Path("X:/out")))
        default = cli.options_from_args(cli.build_parser().parse_args(menu.build_argv(menu.load_state({}))))
        self.assertEqual((default.input_dir, default.output_dir, default.discard_larger), (None, None, False))

    def test_bad_saved_state_falls_back(self):
        from vidpack import menu
        st = menu.load_state({"menu": {"mode": "tpu", "quality_offset": 9, "test_seconds": 5, "input": 3},
                              "output": {"discard_larger": True}})
        self.assertEqual((st["mode"], st["quality_offset"], st["test_seconds"], st["input"]), ("gpu", 3, 20, ""))
        self.assertTrue(st["discard_larger"])         # settings.json default when never saved

    def test_unavailable_codec_is_avoided(self):
        from vidpack import menu
        enc = {("gpu", "hevc"): None, ("gpu", "av1"): "needs RTX 40", ("cpu", "hevc"): None, ("cpu", "av1"): None}
        m = menu.Menu.__new__(menu.Menu)
        m.encoders, m.state = enc, {"mode": "gpu", "codec": "av1"}
        m._fix_codec()
        self.assertEqual(m.state, {"mode": "gpu", "codec": "hevc"})
        m.encoders = {**enc, ("gpu", "hevc"): "no NVIDIA GPU"}
        m.state = {"mode": "gpu", "codec": "hevc"}
        m._fix_codec()
        self.assertEqual(m.state, {"mode": "cpu", "codec": "hevc"})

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


if __name__ == "__main__":
    unittest.main()
