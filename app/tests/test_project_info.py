"""The summary in _info.json of a project folder (extra.vidpack), written through the script of the naming skill.
Run: py -3 -m unittest discover tests"""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_robust
from vidpack.core import pipeline
from vidpack.core.config import load_settings

REAL = Path(load_settings()["project_info"]["script"]).expanduser() if "project_info" in load_settings() else Path("none")
# behaves like the script of the skill, as far as vidpack uses it
SCRIPT = """
import json, sys
from pathlib import Path
_, cmd, folder, program, *pairs = sys.argv
assert cmd == "extra" and len(pairs) <= 10
path = Path(folder) / "_info.json"
info = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"extra": {}}
info["extra"][program] = {k: json.loads(v) for k, v in (p.split("=", 1) for p in pairs)}
path.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
"""


class TestProjectInfo(test_robust.Batch):
    def setUp(self):
        super().setUp()
        self.script = self.root / "info.py"
        self.script.write_text(SCRIPT, encoding="utf-8")
        self.settings["project_info"] = {"enabled": True, "script": str(self.script)}
        self.out = self.root / "260717_Gion_Matsuri"

    def extra(self, folder=None):
        path = (folder or self.out) / "_info.json"
        return json.loads(path.read_text(encoding="utf-8"))["extra"]["vidpack"] if path.exists() else None

    def test_summary_grows_over_runs(self):
        self.add("a.mp4")
        self.compress()
        x = self.extra()
        self.assertEqual(list(x), ["updated", "version", "encoder", "compressed", "copied", "review",
                                   "size_before_gib", "size_after_gib", "cq"])
        self.assertRegex(x["updated"], r"^\d{4}-\d\d-\d\d$")
        self.assertRegex(x["version"], r"^v\d")
        self.assertEqual((x["encoder"], x["compressed"], x["copied"], x["review"], x["cq"]), ("hevc_nvenc p7", 1, 0, 0, "29"))
        self.add("eff.mp4")
        self.add("small.mp4", b"x")                                        # the encode is larger: copied
        self.compress(cq_mode="manual", manual_cq=31)
        x = self.extra()
        self.assertEqual((x["compressed"], x["copied"], x["cq"]), (1, 2, "29"))
        self.add("b.mp4", b"another one")
        self.compress(cq_mode="manual", manual_cq=31)
        self.assertEqual((self.extra()["compressed"], self.extra()["cq"]), (2, "29-31"))

    def test_sizes_and_vmaf(self):
        self.add("a.mp4", b"o" * 540)                                      # 54 MB
        frames = pipeline.quality.VmafResult([94.25] * 9000)
        real = pipeline.quality.vmaf
        with mock.patch.object(pipeline.quality, "vmaf",
                               lambda *a, tag="", **k: frames if tag == "full" else real(*a, tag=tag, **k)):
            self.compress(auto_cq=True)
        x = self.extra()
        self.assertEqual((x["cq"], x["vmaf_min"], len(x)), ("34", 94.2, 10))
        self.assertEqual((x["size_before_gib"], x["size_after_gib"]), (0.05, 0.0))

    def test_score_from_before_a_step_down_is_left_out(self):
        self.add("a.mp4")
        self.compress(auto_cq=True)                                        # the fake check steps down once
        self.assertEqual((self.extra()["cq"], "vmaf_min" in self.extra()), ("33", False))

    def test_failed_check_counts_for_a_look(self):
        self.add("a.mp4")
        with mock.patch.object(pipeline.BatchRunner, "_verify", lambda *a: ["坏了"]):
            self.compress()
        x = self.extra()
        self.assertEqual((x["compressed"], x["copied"], x["review"], "cq" in x), (0, 1, 1, False))

    def test_everything_discarded_leaves_nothing_to_say(self):
        self.add("a.mp4", b"x")
        self.compress(larger="discard")
        self.assertEqual((self.extra(), [m for m in self.log if "_info.json" in m]), (None, []))

    def test_nothing_written_without_a_real_run(self):
        self.add("a.mp4")
        self.run_it(plan_only=True, predict_only=False)
        self.compress(dry_run=True)
        self.run_it()
        self.compress(test_seconds=20)
        self.assertIsNone(self.extra())
        self.compress()
        (self.out / "_info.json").unlink()
        self.compress()                                                    # nothing new compressed
        self.assertIsNone(self.extra())

    def test_which_folder(self):
        for sub in ("260101_Home_Pets", "260102_Nara_Deer/Video", "loose"):
            (self.src / sub).mkdir(parents=True)
            self.add(f"{sub}/a.mp4")
        self.out = self.root / "output"
        self.compress()
        self.assertEqual([p.relative_to(self.out).as_posix() for p in sorted(self.out.rglob("_info.json"))],
                         ["260101_Home_Pets/_info.json", "260102_Nara_Deer/_info.json"])
        self.assertEqual(self.extra(self.out / "260101_Home_Pets")["compressed"], 1)
        self.assertTrue(any("loose" in m and "_info.json" in m for m in self.log))
        self.out = self.root / "260103_Osaka_Fishing" / "Video"            # the output is a part of the project
        self.compress()
        self.assertEqual((self.extra(self.out.parent)["compressed"], self.extra()), (3, None))
        self.out = self.root / "SurveillanceTimelapse"                     # no date, but it has an _info.json
        self.out.mkdir()
        (self.out / "_info.json").write_text('{"summary": "mine", "extra": {"other": 1}}', encoding="utf-8")
        self.compress()
        info = json.loads((self.out / "_info.json").read_text(encoding="utf-8"))
        self.assertEqual((info["summary"], info["extra"]["other"], info["extra"]["vidpack"]["compressed"]), ("mine", 1, 3))

    def test_problems_never_touch_the_videos(self):
        cases = {"missing": None, "fails": "import sys; sys.exit('错误：坏的 JSON')", "hangs": "import time; time.sleep(60)"}
        for name, code in cases.items():
            with self.subTest(name), mock.patch.object(pipeline.project_info, "TIMEOUT", 1):
                self.out = self.root / name / "260717_Gion_Matsuri"
                self.script.unlink(missing_ok=True)
                if code:
                    self.script.write_text(code, encoding="utf-8")
                self.add("a.mp4")
                r = self.compress().results[0]
                self.assertEqual((r.status, r.output.is_file(), self.extra()), ("成功", True, None))
                self.assertEqual(len([m for m in self.log if "_info.json" in m]), 1, self.log)
        self.settings["project_info"]["enabled"] = False
        self.out = self.root / "off" / "260717_Gion_Matsuri"
        self.compress()
        self.assertFalse([m for m in self.log if "_info.json" in m])

    def test_stopped_batch_is_summed_up_too(self):
        self.two()
        real = self.fake_ffmpeg

        def ffmpeg(runner, cmd, expect, idx):
            if idx == 2:
                raise KeyboardInterrupt
            return real(cmd, expect, idx)
        with mock.patch.object(pipeline.BatchRunner, "_run_ffmpeg", ffmpeg):
            self.assertTrue(self.compress().cancelled)
        self.assertEqual(self.extra()["compressed"], 1)

    @unittest.skipUnless(REAL.is_file(), "needs the script of the naming skill")
    def test_with_the_script_of_the_skill(self):
        self.settings["project_info"]["script"] = str(REAL)
        self.add("a.mp4")
        self.compress()
        info = json.loads((self.out / "_info.json").read_text(encoding="utf-8"))
        self.assertEqual((info["date"], info["place"], info["event"], info["videos"]), ("2026-07-17", "Gion", "Matsuri", []))
        self.assertEqual((info["extra"]["vidpack"]["cq"], info["extra"]["vidpack"]["compressed"]), ("29", 1))


if __name__ == "__main__":
    unittest.main()
