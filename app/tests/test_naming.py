"""File names: YYMMDD_HHMMSS_camera_colour_orientation_size[_CMP]. Run: py -3 -m unittest discover tests"""
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_robust
from test_core import SETTINGS, make_info
from vidpack import cli
from vidpack.core import naming, pipeline
from vidpack.core.classify import classify


def turned(w, h, rotation=0, **kw):
    side = [{"side_data_type": "Display Matrix", "rotation": rotation}] if rotation else []
    return make_info(video=dict(kw, width=w, height=h, side_data_list=side))


class TestParts(unittest.TestCase):
    def test_orientation_as_shown(self):
        for args, want in (((3840, 2160), "HOR"), ((2160, 3840), "VRT"), ((3840, 2160, -90), "VRT"),
                           ((3840, 2160, 90), "VRT"), ((3840, 2160, 180), "HOR"), ((1080, 1080), "")):
            with self.subTest(args):
                self.assertEqual(naming.orientation(turned(*args)), want)
        self.assertEqual(naming.orientation(turned(1080, 1080, sample_aspect_ratio="16:9")), "HOR")

    def test_size_by_the_short_side(self):
        for w, h, want in ((3840, 2160, "UHD"), (2160, 3840, "UHD"), (7680, 4320, "UHD"), (3840, 2158, "QHD"),
                           (2560, 1440, "QHD"), (1920, 1080, "FHD"), (1080, 1920, "FHD"), (1280, 720, "LOW")):
            with self.subTest((w, h)):
                self.assertEqual(naming.size_mark(turned(w, h)), want)

    def test_free_name(self):
        for base, taken, want in (
                ("260717_095603_R62_SDR_HOR_UHD_CMP", [], "260717_095603_R62_SDR_HOR_UHD_CMP"),
                ("260717_095603_R62_SDR_HOR_UHD_CMP", ["260717_095603_R62_SDR_HOR_UHD_CMP"],
                 "260717_095603b_R62_SDR_HOR_UHD_CMP"),
                ("260717_095603_R62_SDR_HOR_UHD_CMP", ["260717_095603_R62_SDR_HOR_UHD"],      # the same second, copied
                 "260717_095603b_R62_SDR_HOR_UHD_CMP"),
                ("230926_N001_UNK_SDR_HOR_UHD", ["230901_n001_op3_log_vrt_fhd_cmp"], "230926_N002_UNK_SDR_HOR_UHD"),
                ("name", ["name", "name_2"], "name_3")):
            with self.subTest((base, taken)):
                self.assertEqual(naming.dedupe(base, {t.lower() for t in taken}), want)
        taken, names = set(), []
        for _ in range(28):
            names.append(naming.dedupe("260717_095603_R62_SDR_HOR_UHD", taken))
            taken.add(names[-1].lower())
        self.assertEqual([n[13:16].rstrip("_R") for n in names[24:]], ["y", "z", "aa", "ab"])

    def test_date_in_a_name(self):
        day = datetime(2026, 7, 17)
        for text, want in (("260717_x", day), ("20260717_x", day), ("2026-07-17 x", day), ("260717", day),
                           ("231232_x", None), ("IMG_260717", None), ("2607171_x", None), ("C0001", None)):
            with self.subTest(text):
                self.assertEqual(naming.name_date(text), want)

    def test_cameras(self):
        for make, model, code in (("SONY", "ZV-E1", "ZE1"), ("SONY", "ZV-E10", "SNY"), ("NIKON", "NIKON Z 7_2", "Z72"),
                                  ("Insta360", "Ace Pro 2", "AP2"), ("", "HERO10 Black", "H10"),
                                  ("", "HERO12 Black", "GPR"), ("Nobody", "Brand new", "UNK")):
            with self.subTest(model):
                c = classify(make_info({"make": make, "model": model}), SETTINGS)
                self.assertEqual(c.device_code, code)

    def test_gopro_writes_local_time_as_utc(self):
        info = make_info({"creation_time": "2026-04-12T18:20:30.000000Z"}, exif={"GoPro:Model": "HERO10 Black"})
        c = classify(info, SETTINGS)
        self.assertEqual(naming.capture_time(info, c.device_code, SETTINGS).local, datetime(2026, 4, 12, 18, 20, 30))

    def test_dolby_vision_is_named_after_its_base_layer(self):
        for compat, trc, want in ((4, "arib-std-b67", "HLG"), (1, "smpte2084", "HDR"), (2, "bt709", "SDR"), (0, "", "HDR")):
            v = {"color_transfer": trc, "side_data_list": [{"side_data_type": "DOVI configuration record",
                                                            "dv_profile": 8, "dv_bl_signal_compatibility_id": compat}]}
            c = classify(make_info(video=v), SETTINGS)
            self.assertEqual((c.type, c.hdr), (want, True))        # still never searched
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            cli.build_parser().parse_args(["--type", "DV"])


class TestRuns(test_robust.Batch):
    """Whole runs with fake encodes. self.shots: source name -> capture time and video properties."""

    def setUp(self):
        super().setUp()
        self.shots = {}
        fake = self.fake_probe

        def probe(path, ffprobe, et):
            info = fake(path, ffprobe, et)
            s = dict(self.shots.get(path.name, {}))
            when = s.pop("when", None)
            if when:
                info.format_tags["com.apple.quicktime.creationdate"] = when
                info.format_tags.update({"make": "Canon", "model": "Canon EOS R6m2"})
            info.video.update(s)
            return info
        p = mock.patch.object(pipeline, "probe_file", probe)
        p.start()
        self.addCleanup(p.stop)

    def shot(self, name, when="2026-07-17T09:56:03+0900", content=None, **video):
        self.shots[name] = dict(video, when=when)
        return self.add(name, content or name.encode() * 3)

    def names(self, **kw):
        return {str(r.rel_source): r.out_name for r in self.compress(**kw).results}

    def test_full_name(self):
        self.shot("a.mp4")
        self.shot("eff.mp4")
        self.shot("v.mov", width=3840, height=2160, side_data_list=[{"side_data_type": "Display Matrix", "rotation": -90}])
        self.assertEqual(self.names(), {"a.mp4": "260717_095603_R62_SDR_HOR_FHD_CMP.mp4",
                                        "eff.mp4": "260717_095603b_R62_SDR_HOR_FHD.mp4",          # copied, not compressed
                                        "v.mov": "260717_095603_R62_SDR_VRT_UHD_CMP.mp4"})
        self.assertEqual({r.status for r in self.compress().results}, {"跳过"})

    def test_original_already_made_by_ffmpeg(self):
        self.shot("eff.mp4", tags={"encoder": "Lavc62.11.100 hevc_nvenc"})
        self.assertEqual(self.names()["eff.mp4"], "260717_095603_R62_SDR_HOR_FHD_CMP.mp4")

    def test_original_in_place_of_the_encode_is_not_marked(self):
        src = self.shot("a.mov", content=b"x")                     # 100 kB: the fake encode is larger
        self.assertEqual(self.names()["a.mov"], "260717_095603_R62_SDR_HOR_FHD.mov")
        self.out = self.root / "out2"
        src = self.shot("a.mov", content=b"original")
        with mock.patch.object(pipeline.BatchRunner, "_verify", lambda *a: ["坏了"]):
            self.assertEqual(self.names()["a.mov"], "260717_095603_R62_SDR_HOR_FHD.mov")
        self.assertTrue(src.is_file())
        self.assertEqual({r.status for r in self.compress().results}, {"跳过"})

    def test_no_capture_time_gives_a_number(self):
        for name, day in (("clip10.mp4", 3), ("clip2.mp4", 5), ("260412_party.mp4", 1)):
            os.utime(self.add(name, name.encode() * 2), (datetime(2026, 3, day).timestamp(),) * 2)
        want = {"260412_party.mp4": "260412_N001_UNK_SDR_HOR_FHD_CMP.mp4",
                "clip2.mp4": "260305_N002_UNK_SDR_HOR_FHD_CMP.mp4",
                "clip10.mp4": "260303_N003_UNK_SDR_HOR_FHD_CMP.mp4"}
        self.assertEqual(self.names(), want)
        self.assertTrue(any("没有可用的拍摄时间" in m for m in self.log))
        os.utime(self.add("clip1.mp4", b"added later"), (datetime(2026, 3, 1).timestamp(),) * 2)
        (self.out / want["clip2.mp4"]).unlink()
        again = self.names()                                       # finished ones keep theirs, a lost one gets it back
        self.assertEqual((again["clip1.mp4"], again["clip2.mp4"]),
                         ("260301_N004_UNK_SDR_HOR_FHD_CMP.mp4", want["clip2.mp4"]))

    def test_quick_test_does_not_use_up_numbers(self):
        self.add("a.mp4")
        self.assertRegex(self.names(test_seconds=20)["a.mp4"], r"^\d{6}_N001_.*_CMP_test20s\.mp4$")
        self.assertRegex(self.names()["a.mp4"], r"^\d{6}_N001_.*_CMP\.mp4$")

    def test_date_of_the_folder(self):
        old, self.src = self.src, self.root / "260412_Nijojo_Sakura"
        old.rename(self.src)
        self.add("a.mp4")
        self.assertEqual(self.names()["a.mp4"], "260412_N001_UNK_SDR_HOR_FHD_CMP.mp4")

    def test_date_already_in_the_name_stays(self):
        self.shot("260717_same day.mp4")
        self.shot("260716_other day.mp4", when="2026-07-17T10:00:00+0900")
        self.shot("260715_0956_R62_SDR.mp4", when="2026-07-17T10:00:01+0900")
        self.shot("260714_095610_R62_SDR_HOR_FHD.mp4", when=None)
        n = self.names()
        self.assertEqual(n["260717_same day.mp4"], "260717_095603_R62_SDR_HOR_FHD_CMP.mp4")
        self.assertEqual(n["260716_other day.mp4"], "260716_N001_R62_SDR_HOR_FHD_CMP.mp4")
        self.assertEqual(n["260715_0956_R62_SDR.mp4"], "260715_0956_R62_SDR_HOR_FHD_CMP.mp4")   # no made-up seconds
        self.assertEqual(n["260714_095610_R62_SDR_HOR_FHD.mp4"], "260714_095610_UNK_SDR_HOR_FHD_CMP.mp4")

    def test_square_is_left_out_until_decided(self):
        self.shot("a.mp4", width=1080)
        r = self.compress().results[0]
        self.assertEqual((r.status, self.mp4s()), ("跳过", []))
        self.assertIn("正方形", r.notes[0])
        self.assertTrue(any("正方形" in m and "a.mp4" in m for m in self.log))
        self.settings["naming"] = dict(self.settings["naming"], square="VRT")
        self.assertEqual(self.names()["a.mp4"], "260717_095603_R62_SDR_VRT_FHD_CMP.mp4")


if __name__ == "__main__":
    unittest.main()
