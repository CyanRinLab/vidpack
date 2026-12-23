"""Things that go wrong: stops, locked or damaged files, odd names. Run: py -3 -m unittest discover tests"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import test_predict
from vidpack import app, cli, gui, menu, options
from vidpack.core import metadata, pipeline, quality
from vidpack.core.config import ConfigError, load_presets, load_settings
from vidpack.core.events import CancelToken, FileProgress, FileResult, LogEvent, Reporter
from vidpack.core.history import ErrorLogSink
from vidpack.core.manifest import DONE, FAILED, Manifest
from vidpack.core.metadata import KeyMeta
from vidpack.core.naming import capture_time
from vidpack.core.probe import MediaInfo
from vidpack.core.tools import Cancelled, ToolTimeout, run


class Batch(test_predict.TestPredict):
    """The fake encodes of test_predict, used for compressions."""

    def compress(self, **kw):
        return self.run_it(**dict(dict(predict_only=False, auto_cq=False), **kw))

    def mp4s(self, folder=None):
        return sorted(p.name for p in (folder or self.out).glob("*.mp4"))

    def entries(self):
        return json.loads((self.out / "vidpack_manifest.json").read_text(encoding="utf-8"))["entries"]

    def two(self):
        self.add("a.mp4")
        self.add("b.mp4", b"another")


# only the helpers of TestPredict are wanted here, not its tests again
for _n in [n for n in dir(test_predict.TestPredict) if n.startswith("test_")]:
    setattr(Batch, _n, None)


class TestBatch(Batch):
    def test_ctrl_c_in_the_whole_file_check_keeps_the_finished_file(self):
        self.add("a.mp4")
        real = quality.vmaf

        def vmaf(*a, tag="", **k):
            if tag == "full":
                raise KeyboardInterrupt
            return real(*a, tag=tag, **k)
        with mock.patch.object(quality, "vmaf", vmaf):
            s = self.compress(auto_cq=True)
        self.assertEqual([r.status for r in s.results], ["成功"])
        self.assertTrue(self.cancel.cancelled)
        self.assertEqual([e["status"] for e in self.entries().values()], [DONE])
        first = self.mp4s()
        self.assertEqual([r.status for r in self.compress(auto_cq=True).results], ["跳过"])
        self.assertEqual(self.mp4s(), first)                     # no second copy named _2

    def test_ctrl_c_while_encoding_leaves_nothing(self):
        self.two()

        def ffmpeg(runner, cmd, expect, idx):
            Path(cmd[-1]).write_bytes(b"half")
            raise KeyboardInterrupt
        with mock.patch.object(pipeline.BatchRunner, "_run_ffmpeg", ffmpeg):
            s = self.compress()
        self.assertEqual((s.cancelled, len(s.results)), (True, 1))
        self.assertEqual([p.name for p in self.out.iterdir()], [])

    def test_one_locked_output_does_not_stop_the_batch(self):
        self.two()
        real, hit = os.replace, []

        def replace(a, b):
            if ".partial" in str(a) and not hit:
                hit.append(a)
                raise PermissionError("in use")
            return real(a, b)
        with mock.patch.object(pipeline.os, "replace", replace):
            s = self.compress(larger="keep")
        self.assertEqual(s.results[0].status, "失败")
        self.assertIn("in use", s.results[0].notes[0])
        self.assertTrue(s.results[1].output.is_file())
        self.assertEqual([p.name for p in self.out.iterdir() if "partial" in p.name], [])
        self.assertEqual(self.entries()["a.mp4"]["status"], FAILED)

    def test_step_down_that_cannot_replace_the_file_keeps_the_first_one(self):
        self.add("a.mp4")
        good = self.compress(auto_cq=True, output_dir=self.root / "free").results[0]
        self.assertEqual((good.quality, "整片校验降 1 档" in good.q_note), (test_predict.BEST - 1, True))
        real, n = os.replace, []

        def replace(a, b):
            if ".partial" in str(a):
                n.append(a)
                if len(n) == 2:                                  # the first output is open in a player
                    raise PermissionError("in use")
            return real(a, b)
        with mock.patch.object(pipeline.os, "replace", replace):
            r = self.compress(auto_cq=True).results[0]
        self.assertEqual((len(n), r.quality, r.output.is_file()), (2, test_predict.BEST, True))
        self.assertTrue(any("无法替换" in x for x in r.notes))
        self.assertEqual([p.name for p in self.out.iterdir() if "partial" in p.name], [])

    def test_failed_check_or_file_time_keeps_the_file(self):
        for target, name in ((pipeline.BatchRunner, "_verify"), (metadata, "set_file_times")):
            with self.subTest(name), mock.patch.object(target, name, mock.Mock(side_effect=PermissionError("x"))):
                self.add(name + ".mp4")
                self.compress(larger="keep")
                self.assertEqual(self.entries()[name + ".mp4"]["status"], DONE)

    def test_names_in_folders_with_capitals_do_not_collide(self):
        (self.src / "DCIM").mkdir()
        z = self.add("DCIM/z.mp4")
        os.utime(z, (1.7e9, 1.7e9))
        self.compress(larger="keep")
        out = self.out / "DCIM"
        (out / self.mp4s(out)[0]).unlink()                       # deleted by the user: z is encoded again
        a = self.add("DCIM/a.mp4", b"another")
        os.utime(a, (1.7e9, 1.7e9))
        s = self.compress(larger="keep")
        self.assertEqual(len({r.out_name for r in s.results}), 2)
        self.assertEqual(len(self.mp4s(out)), 2)

    def test_damaged_history_database_does_not_stop_the_search(self):
        self.add("a.mp4")
        self.logs.mkdir()
        (self.logs / "vidpack_history.sqlite").write_bytes(b"garbage" * 500)
        s = self.compress(auto_cq=True)
        self.assertTrue(s.results[0].q_note.startswith("自动"), s.results[0].q_note)

    def test_locked_record_is_written_with_the_next_file(self):
        self.two()
        real, n = Manifest.save, []

        def save(m):
            n.append(1)
            if len(n) == 1:
                raise PermissionError("locked")
            real(m)
        with mock.patch.object(Manifest, "save", save):
            self.compress(larger="keep")
        self.assertEqual({k: e["status"] for k, e in self.entries().items()}, {"a.mp4": DONE, "b.mp4": DONE})

    def test_larger_choices(self):
        def bigger(runner, cmd, expect, idx):
            Path(cmd[-1]).write_bytes(b"x" * 10 ** 6)
            return 0, ""
        src = self.add("a.mov")
        with mock.patch.object(pipeline.BatchRunner, "_run_ffmpeg", bigger):
            s = self.compress(larger="copy")
            self.assertEqual(s.results[0].output.suffix, ".mov")
            self.assertEqual(s.results[0].output.read_bytes(), src.read_bytes())
            self.assertEqual([p.suffix for p in self.out.iterdir()].count(".mp4"), 0)
            self.assertEqual(self.compress(larger="copy").results[0].status, "跳过")
            self.add("b.mov", b"second")
            self.compress(larger="discard")
            self.assertEqual(self.mp4s(), [])
            self.assertEqual(self.compress(larger="discard").results[-1].status, "跳过")
        self.assertTrue(src.is_file())

    def test_equal_size_counts_as_larger(self):
        size = self.add("a.mp4").stat().st_size

        def same(runner, cmd, expect, idx):
            Path(cmd[-1]).write_bytes(b"x" * size)
            return 0, ""
        with mock.patch.object(pipeline.BatchRunner, "_run_ffmpeg", same):
            self.assertEqual(self.compress(larger="keep").results[0].status, "比原文件大")

    def test_ffmpeg_error_is_a_failure_even_with_a_file(self):
        self.two()

        def broken(runner, cmd, expect, idx):
            Path(cmd[-1]).write_bytes(b"half")
            return 1, "first line\nNo space left on device\n"
        with mock.patch.object(pipeline.BatchRunner, "_run_ffmpeg", broken):
            s = self.compress()
        self.assertEqual([r.status for r in s.results], ["失败", "失败"])
        self.assertIn("No space left", s.results[0].notes[-1])
        self.assertEqual([p.name for p in self.out.iterdir()], ["vidpack_manifest.json"])
        self.assertEqual({e["status"] for e in self.entries().values()}, {FAILED})
        self.assertEqual([r.status for r in self.compress(larger="keep").results][0], "成功")    # tried again

    def test_command_carries_the_colour_and_ignores_the_rotation(self):
        self.add("hlg.mp4")
        cmds = []

        def ffmpeg(runner, cmd, expect, idx):
            cmds.append(cmd)
            Path(cmd[-1]).write_bytes(b"x")
            return 0, ""
        with mock.patch.object(pipeline.BatchRunner, "_run_ffmpeg", ffmpeg):
            self.compress()
        c = cmds[0]
        self.assertEqual((c[c.index("-color_trc") + 1], c[c.index("-color_primaries") + 1]), ("arib-std-b67", "bt2020"))
        self.assertLess(c.index("-noautorotate"), c.index("-i"))
        self.assertNotIn("-itsoffset", c)

    def test_output_folder_rules(self):
        self.add("a.mp4")
        self.out = self.src
        self.assertRaises(ValueError, self.compress)
        self.out = self.src / "done"                             # output inside the input folder
        self.compress(larger="keep")
        self.assertEqual([r.status for r in self.compress(larger="keep").results], ["跳过"])

    def test_quick_test_is_not_recorded_as_done(self):
        self.add("a.mp4")
        name = self.compress(larger="keep", test_seconds=20).results[0].out_name
        self.assertTrue(name.endswith("_test20s.mp4"), name)
        self.assertEqual(self.compress(larger="keep").results[0].status, "成功")

    def test_efficient_source_is_copied_unchanged(self):
        src = self.add("eff.mp4")
        s = self.compress()
        self.assertEqual(s.results[0].output.read_bytes(), src.read_bytes())
        self.assertEqual(s.results[0].output.stat().st_mtime_ns, src.stat().st_mtime_ns)
        self.assertEqual(self.full_encodes, 0)


class TestFiles(unittest.TestCase):
    def setUp(self):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        self.dir = Path(box.name)

    def test_damaged_manifest_is_kept_under_another_name(self):
        for data in (b"\xff\xfe{\x00", b"[]", b'{"entries": null}', b'{"entries": {"a": 1}}', b"{"):
            with self.subTest(data):
                d = Path(tempfile.mkdtemp(dir=self.dir))
                (d / "vidpack_manifest.json").write_bytes(data)
                m = Manifest(d)
                self.assertEqual(m.entries, {})
                self.assertIn("broken", m.problem)
                self.assertEqual([p.read_bytes() for p in d.iterdir()], [data])

    def test_unreadable_manifest_is_not_overwritten(self):
        (self.dir / "vidpack_manifest.json").write_text('{"entries": {}}')
        with mock.patch.object(Path, "read_bytes", side_effect=PermissionError("locked")):
            self.assertRaises(RuntimeError, Manifest, self.dir)
        self.assertTrue((self.dir / "vidpack_manifest.json").exists())

    def test_damaged_settings_are_a_config_error(self):
        for data in ('{"a": "中文"}'.encode("gbk"), b"[1]", b"{"):
            with self.subTest(data):
                (self.dir / "settings.json").write_bytes(data)
                self.assertRaises(ConfigError, load_settings, base_dir=self.dir)

    def test_files_dated_1970_or_earlier(self):
        def when(mtime):
            i = MediaInfo(path=Path("a.mp4"), size=1, mtime=mtime, mtime_ns=0, ctime=0, duration=1, format_tags={},
                          video={}, audio=[])
            return capture_time(i).aware
        for t in (0, -5e8):
            self.assertEqual(when(t).astimezone(timezone.utc).timestamp(), t)
        self.assertEqual(when(1.7e9).replace(tzinfo=None), datetime.fromtimestamp(1.7e9))

    def test_error_log_that_cannot_be_written_is_ignored(self):
        ErrorLogSink(self.dir)(LogEvent("error", "x"))           # the path is a folder

    def test_metadata_compare(self):
        full = KeyMeta("2026-01-02T03:04:05+09:00", "35.0 139.0", "Apple", "iPhone")
        self.assertEqual(metadata.compare(full, full), [])
        self.assertEqual(metadata.compare(KeyMeta(), full), [])
        self.assertEqual(len(metadata.compare(full, KeyMeta())), 4)
        self.assertEqual(len(metadata.compare(full, KeyMeta("2025-01-02T03:04:05+09:00", "0 0", "Apple", "iPhone"))), 2)


class TestProcess(unittest.TestCase):
    SLEEP = [sys.executable, "-c", "import time; time.sleep(30)"]

    def test_timeout_is_a_normal_error(self):
        self.assertRaises(ToolTimeout, run, self.SLEEP, timeout=0.3)
        self.assertRaises(ToolTimeout, run, self.SLEEP, timeout=0.3, cancel=SimpleNamespace(cancelled=False))
        self.assertTrue(issubclass(ToolTimeout, RuntimeError))

    def test_cancel_stops_the_tool(self):
        self.assertRaises(Cancelled, run, self.SLEEP, cancel=SimpleNamespace(cancelled=True))

    def test_output_and_exit_code(self):
        r = run([sys.executable, "-c", "import sys; print('ok'); sys.exit(3)"], cancel=SimpleNamespace(cancelled=False))
        self.assertEqual((r.returncode, r.stdout.strip()), (3, "ok"))


    def test_progress(self):
        """_run_ffmpeg with a script in place of FFmpeg."""
        seen, code = [], ("import sys\nfor t in (1, 2):\n"
                          "    print(f'fps=30\\nspeed=2.0x\\nout_time_us={t * 1000000}', flush=True)\n"
                          "sys.stderr.write('oops'); sys.exit(4)")
        runner = SimpleNamespace(cancel=CancelToken(), rep=Reporter(seen.append))
        r = pipeline.BatchRunner._run_ffmpeg(runner, [sys.executable, "-c", code], 4.0, 7)
        self.assertEqual(r, (4, "oops"))
        self.assertEqual([(type(e), e.index, e.fraction, e.eta_seconds) for e in seen],
                         [(FileProgress, 7, 0.25, 1.5), (FileProgress, 7, 0.5, 1.0)])

    def test_a_failing_listener_does_not_leave_ffmpeg_running(self):
        def listener(ev):
            raise KeyError("listener")
        runner = SimpleNamespace(cancel=CancelToken(), rep=SimpleNamespace(emit=listener))
        procs, real = [], pipeline.subprocess.Popen
        with mock.patch.object(pipeline.subprocess, "Popen", lambda *a, **k: procs.append(real(*a, **k)) or procs[0]):
            self.assertRaises(KeyError, pipeline.BatchRunner._run_ffmpeg, runner,
                              [sys.executable, "-c", "import time; print('out_time_us=1', flush=True); time.sleep(30)"],
                              4.0, 1)
        self.assertIsNotNone(procs[0].poll())
        procs[0].stdout.close()
        procs[0].stderr.close()


class TestVerify(unittest.TestCase):
    """The check of a finished file: what it must complain about."""
    COLOUR = {"color_primaries": "bt2020", "color_transfer": "smpte2084", "color_space": "bt2020nc", "color_range": "tv"}

    def notes(self, out_video, duration=10.0, src_extra=None):
        turned = {"side_data_type": "Display Matrix", "rotation": -90}
        src = dict(self.COLOUR, side_data_list=[turned] + (src_extra or []))
        info = MediaInfo(path=Path("a.mov"), size=1, mtime=0, mtime_ns=0, ctime=0, duration=10.0, format_tags={},
                         video=src, audio=[])
        out = dict({"codec_type": "video", "codec_name": "hevc", "avg_frame_rate": "30/1"}, **self.COLOUR,
                   side_data_list=[turned])
        out.update(out_video)
        runner = SimpleNamespace(rep=Reporter(), tools=SimpleNamespace(ffprobe=""), et=SimpleNamespace(available=False))
        res = FileResult(Path("a.mov"), "a.mov")
        data = {"streams": [out], "format": {"duration": str(duration)}, "frames": []}
        with mock.patch.object(pipeline, "ffprobe_json", return_value=data):
            pipeline.BatchRunner._verify(runner, SimpleNamespace(info=info, cls=SimpleNamespace(base="HLG")),
                                         Path("b.mp4"), 10.0, res)
        return " ".join(res.notes)

    def test_complaints(self):
        hdr10 = [{"side_data_type": "Mastering display metadata"}, {"side_data_type": "Content light level metadata"}]
        dovi = [{"side_data_type": "DOVI configuration record"}]
        self.assertEqual(self.notes({}), "")
        self.assertIn("时长", self.notes({}, duration=8.0))
        self.assertIn("传递函数", self.notes({"color_transfer": "bt709"}))
        self.assertIn("色域", self.notes({"color_primaries": "unknown"}))
        self.assertIn("旋转", self.notes({"side_data_list": []}))
        self.assertIn("母版", self.notes({}, src_extra=hdr10))
        self.assertIn("MaxCLL", self.notes({}, src_extra=hdr10))
        self.assertIn("杜比视界层已丢失", self.notes({}, src_extra=dovi))


class ScriptedUi:
    """Answers the menu's prompts with a list of values; each must really be on offer."""
    interactive = False
    q = SimpleNamespace(Choice=lambda title, value=None, disabled=None: SimpleNamespace(value=value, disabled=disabled),
                        Separator=lambda *a: SimpleNamespace(value=None, disabled=True))

    def __init__(self, *answers):
        self.answers = list(answers)

    def select(self, message, choices, default=None, esc_hint=""):
        a = self.answers.pop(0)
        if a != menu.BACK and a not in [c.value for c in choices if not c.disabled]:
            raise AssertionError(f"{a!r} is not offered at {message!r}")
        return a

    def clear(self):
        pass


class TestMenu(Batch):
    def drive(self, *answers):
        self.settings.pop("menu", None)
        self.settings["paths"] = {"default_input": str(self.src), "default_output": str(self.out)}
        self.saved = []
        tools = SimpleNamespace(ffmpeg="ffmpeg", ffprobe="ffprobe", exiftool=None, ffmpeg_version="9.1")
        ui = ScriptedUi(*answers)
        m = menu.Menu(ui, self.settings, self.presets, tools, {}, save=self.saved.append)
        with mock.patch("builtins.print"):
            self.assertEqual(m.run(), 0)
        self.assertEqual(ui.answers, [])
        return m

    def test_quick_start_compresses_and_statistics_open(self):
        self.add("a.mp4")
        self.drive("quick", "go", "menu", "stats", "back", "history", "预测", "all", "back", "exit")
        self.assertEqual(len(list(self.out.iterdir())), 2)       # the video (or its copy) and the record

    def test_nothing_runs_without_a_yes(self):
        self.add("a.mp4")
        self.drive("quick", "back", "last", menu.BACK, "test", "back", "predict", "start", "back", menu.BACK, "exit")
        self.assertFalse(self.out.exists())

    def test_changes_are_saved_and_reset(self):
        m = self.drive("custom", "group:auto", "auto_cq", True, menu.BACK, "group:advanced", "larger", "keep", menu.BACK,
                       menu.BACK, menu.BACK)
        self.assertEqual((m.state["auto_cq"], m.state["larger"]), (True, "keep"))
        self.assertEqual(self.saved[-1]["menu"]["larger"], "keep")
        m = self.drive("custom", "group:advanced", "larger", "keep", menu.BACK, "reset", "yes", menu.BACK, menu.BACK)
        self.assertEqual(m.state["larger"], "copy")

    def test_predict_from_the_menu(self):
        self.add("a.mp4")
        self.drive("predict", "start", "go", "exit")
        self.assertFalse(self.out.exists())
        self.assertEqual(len(list((self.logs / "predictions").iterdir())), 1)


class TestShells(unittest.TestCase):
    def test_window_settings_and_order_of_steps(self):
        saved, presets = [], load_presets()
        api = gui.Api()
        self.addCleanup(api._outbox.put, None)
        api._s = app.Session(load_settings(), presets, SimpleNamespace(), {("gpu", "av1"): "no AV1"}, save=saved.append)
        api._state = options.defaults(api._s.settings)
        self.assertIn("error", api.start())                      # nothing previewed
        self.assertIn("error", api.prepare("nonsense"))
        self.assertIn("error", api.set_option("input", str(Path(__file__).parent / "missing")))
        self.assertIn("error", api.set_option("input", __file__))
        self.assertIn("error", api.set_option("codec", "av1"))
        self.assertIn("error", api.set_option("larger", "sideways"))
        self.assertIn("error", api.set_custom("auto_range_rel", [1, 9999]))
        self.assertEqual(saved, [])
        self.assertNotIn("error", api.set_option("larger", "keep"))
        self.assertNotIn("error", api.set_custom("auto_range_rel", [33, 27]))
        base = presets["presets"]["hevc-gpu"]["quality"]
        self.assertEqual(saved[-1]["menu"]["auto_range_rel"], [27 - base, 33 - base])
        self.assertEqual(saved[-1]["menu"]["larger"], "keep")
        with mock.patch.object(api, "_running", return_value=True):
            for r in (api.set_option("larger", "copy"), api.reset(), api.prepare("quick")):
                self.assertIn("error", r)

    def api(self, run_):
        api, sent = gui.Api(), []
        self.addCleanup(api._outbox.put, None)
        api._push = lambda kind, data: sent.append((kind, data))
        api._s = SimpleNamespace(run=run_)
        return api, sent

    def test_window_always_hears_that_the_run_ended(self):
        prep = SimpleNamespace(preview={"predict": False}, plan=SimpleNamespace(out_dir="out"))
        for exc, error, cancelled in ((KeyError("odd"), "'odd'", False), (Cancelled(), "", True)):
            with self.subTest(exc):
                api, sent = self.api(mock.Mock(side_effect=exc))
                api._run(prep)
                self.assertEqual([k for k, _ in sent], ["done"])
                self.assertEqual((sent[0][1]["error"], sent[0][1]["cancelled"]), (error, cancelled))

    def test_cli_exit_codes(self):
        def code(**kw):
            runner = SimpleNamespace(run=mock.Mock(**kw))
            with mock.patch.object(cli, "find_tools"), mock.patch.object(cli, "make_runner", return_value=runner), \
                    mock.patch("builtins.print"), mock.patch.object(cli, "_prepare_console"):
                return cli.main(["--no-color"])
        done = lambda *st, cancelled=False: SimpleNamespace(cancelled=cancelled,
                                                            results=[SimpleNamespace(status=s) for s in st])
        self.assertEqual(code(return_value=done("成功", "跳过")), 0)
        self.assertEqual(code(return_value=done("成功", "失败")), 1)
        self.assertEqual(code(return_value=done("成功", cancelled=True)), 130)
        self.assertEqual(code(side_effect=KeyboardInterrupt), 130)
        self.assertEqual(code(side_effect=PermissionError("no access")), 2)


if __name__ == "__main__":
    unittest.main()
