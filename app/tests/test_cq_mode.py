"""CQ modes (preset / automatic / by hand) and the adjustable range of the automatic search.
Run: py -3 -m unittest discover tests"""
import math
import unittest
from types import SimpleNamespace
from unittest import mock

import test_core
import test_ffmpeg
import test_predict
import test_robust
import test_safety
from vidpack import app, cli, gui, menu, options
from vidpack.core import backends, quality
from vidpack.core.config import load_presets
from vidpack.core.history import History

try:
    GPU = test_ffmpeg.READY and backends.select_backend("gpu", "hevc", test_ffmpeg.TOOLS, load_presets())[1] == "hevc-gpu"
except RuntimeError:
    GPU = False


class Fakes(test_robust.Batch):
    best = 34                                   # the highest CQ the samples pass at

    def setUp(self):
        super().setUp()
        self.used = []

    def fake_vmaf(self, ffmpeg, dist, ref, work, tag="", **kw):
        if tag == "full":
            return quality.VmafResult([95.0] * 9000)
        q = int(tag.split("_")[0][1:])
        return quality.VmafResult([93.0 + 0.4 * (self.best + 0.5 - q)] * 120)

    def fake_ffmpeg(self, cmd, expect, idx):
        self.used.append(int(cmd[cmd.index("-cq") + 1]))
        return super().fake_ffmpeg(cmd, expect, idx)

    def one(self, **kw):
        """Compress one file; (CQ of the real encode, its result, its record)."""
        self.used.clear()
        self.out = self.root / f"out{len(list(self.root.glob('out*')))}"
        r = self.compress(**dict(dict(larger="keep"), **kw)).results[0]
        return self.used[-1], r, self.rows()[-1]


class TestByHand(Fakes):
    def test_used_exactly_as_given(self):
        self.add("a.mp4")
        for q in (1, 15, 29, 38, 51):
            with self.subTest(q):
                used, r, rec = self.one(cq_mode="manual", manual_cq=q, quality_offset=-2)
                self.assertEqual((used, r.quality, r.q_note, self.encodes), (q, q, "手动", []))
                self.assertEqual((rec["final_q"], rec["q_source"], rec["cq_mode"], rec["manual_cq"], rec["offset"],
                                  rec["auto_lo"], rec["limit_hit"], rec["full_mean"]),
                                 (q, "manual", "manual", q, 0, None, None, None))

    def test_no_bonus_and_no_exception_for_hdr(self):
        real = self.fake_probe
        for name, fmt in (("a422.mp4", "yuv422p10le"), ("hlg.mp4", "yuv422p10le")):
            for p in self.src.iterdir():
                p.unlink()
            self.add(name)

            def probe(path, *a):
                i = real(path, *a)
                i.video["pix_fmt"] = fmt
                return i
            with mock.patch("vidpack.core.pipeline.probe_file", probe):
                self.assertEqual(self.one(cq_mode="manual", manual_cq=38)[0], 38)

    def test_refused_before_anything_is_encoded(self):
        self.add("a.mp4")
        for q, want in ((0, "1～51"), (52, "1～51"), (-1, "1～51"), (None, "没有填")):
            with self.subTest(q), self.assertRaisesRegex(ValueError, want):
                self.compress(cq_mode="manual", manual_cq=q)
        self.assertEqual((self.full_encodes, self.encodes, self.rows()), (0, [], []))

    def hints(self, **kw):
        self.one(**kw)
        return [m for m in self.log if "超出校准范围" in m]

    def test_one_hint_outside_the_calibrated_range(self):
        self.add("a.mp4")
        self.add("b.mp4", b"another")
        for q in (24, 30, 36):
            self.assertEqual(self.hints(cq_mode="manual", manual_cq=q), [])
        for q, larger in ((23, False), (37, False), (20, False), (19, True)):
            got = self.hints(cq_mode="manual", manual_cq=q)
            self.assertEqual((len(got), "可能比原片还大" in got[0]), (1, larger), got)

    def test_vmaf_only_when_asked_for(self):
        self.add("a.mp4")
        _, r, rec = self.one(cq_mode="manual", manual_cq=38, measure_vmaf=True)
        self.assertEqual((r.quality, rec["full_mean"], rec["full_p5"], rec["check_steps"]), (38, 95.0, 95.0, None))
        self.assertTrue(any("VMAF 平均 95.00" in m for m in self.log))
        (self.src / "a.mp4").unlink()
        self.add("hlg.mp4")
        self.assertIsNone(self.one(cq_mode="manual", manual_cq=38, measure_vmaf=True)[2]["full_mean"])
        self.assertTrue(any("HDR 不测 VMAF" in m for m in self.log))

    def test_vmaf_that_fails_keeps_the_file(self):
        self.add("a.mp4")
        with mock.patch.object(quality, "vmaf", mock.Mock(side_effect=RuntimeError("no"))):
            _, r, _ = self.one(cq_mode="manual", manual_cq=38, measure_vmaf=True)
        self.assertEqual((r.status, r.output.is_file()), ("成功", True))

    def test_larger_rule_and_quick_test(self):
        src = self.add("a.mp4", b"x")                       # 100 kB, the fake encode is 600 kB
        _, r, _ = self.one(cq_mode="manual", manual_cq=20, larger="copy")
        self.assertEqual((r.encoder, r.output.read_bytes() == src.read_bytes()), ("直接复制", True))
        self.assertEqual(self.one(cq_mode="manual", manual_cq=20, test_seconds=20)[0], 20)

    def test_another_cq_counts_as_a_changed_setting(self):
        self.add("a.mp4")
        kw = dict(cq_mode="manual", redo_changed=True, larger="keep")
        self.compress(manual_cq=30, **kw)
        self.assertEqual(self.compress(manual_cq=30, **kw).results[0].status, "跳过")
        self.assertEqual(self.compress(manual_cq=31, **kw).results[0].quality, 31)


class TestRange(Fakes):
    def test_default_is_24_to_36(self):
        self.add("a.mp4")
        for best, want, hit in ((30, 30, None), (34, 34, None), (24, 24, "下限"), (36, 36, "上限"), (40, 36, "上限"),
                                (20, 24, "下限")):
            with self.subTest(best):
                self.best = best
                _, r, rec = self.one(cq_mode="auto", full_check=False)
                self.assertEqual((r.quality, rec["limit_hit"], rec["auto_lo"], rec["auto_hi"], rec["cq_mode"]),
                                 (want, hit, 24, 36, "auto"))
                self.assertEqual([m for m in self.log if "超出校准范围" in m], [])
                self.assertEqual(any(f"撞{hit}" in m for m in self.log), bool(hit))
                self.assertEqual("撞" in r.q_note, bool(hit))

    def test_wider_range_goes_past_36(self):
        self.add("a.mp4")
        for best, want, hit in ((40, 40, None), (42, 42, "上限"), (50, 42, "上限"), (21, 21, None), (10, 20, "下限")):
            with self.subTest(best):
                self.best = best
                _, r, rec = self.one(cq_mode="auto", auto_lo=20, auto_hi=42, full_check=False)
                self.assertEqual((r.quality, rec["limit_hit"]), (want, hit))
                self.assertLessEqual(rec["trial_count"], 5)
                self.assertEqual(sum("超出校准范围" in m for m in self.log), 1)

    def test_bad_ranges_are_refused(self):
        self.add("a.mp4")
        for kw, want in ((dict(auto_lo=36, auto_hi=24), "小于"), (dict(auto_lo=30, auto_hi=30), "小于"),
                         (dict(auto_lo=0), "1～51"), (dict(auto_hi=52), "1～51"), (dict(auto_range=(30, 30)), "小于")):
            with self.subTest(kw), self.assertRaisesRegex(ValueError, want):
                self.compress(cq_mode="auto", **kw)
        self.assertEqual((self.full_encodes, self.encodes), (0, []))
        self.assertNotEqual(self.one(auto_lo=36, auto_hi=24)[1].status, "失败")       # not searching: not used

    def test_step_down_to_the_bottom_is_a_hit_too(self):
        self.add("a.mp4")
        self.best = 25
        real = self.fake_vmaf
        bad = lambda *a, tag="", **kw: quality.VmafResult([95.0] * 3600 + [80.0] * 20 + [95.0] * 5380) \
            if tag == "full" else real(*a, tag=tag, **kw)
        with mock.patch.object(quality, "vmaf", bad):
            _, r, rec = self.one(cq_mode="auto")
        self.assertEqual((r.quality, rec["check_q_before"], rec["limit_hit"]), (24, 25, "下限"))

    def test_statistics_count_the_hits(self):
        for i in range(3):
            self.add(f"{i}.mp4", b"%d" % i)
        self.best = 40
        self.one(cq_mode="auto", full_check=False)
        st = History(self.logs).class_stats()[0]
        self.assertEqual((st.searched, st.top_hits, st.bottom_hits), (3, 3, 0))
        t = app.Session(self.settings, self.presets, tools=object(), encoders={}, save=lambda p: None).stats_table()
        self.assertEqual(len(t["heads"]), len(t["rows"][0]))
        self.assertIn("上限 3", t["rows"][0][t["heads"].index("撞限")])

    def test_prediction_belongs_to_its_range(self):
        self.add("a.mp4")
        self.run_it(full_check=False)
        self.one(cq_mode="auto", full_check=False)
        self.assertEqual(self.encodes, [])
        self.one(cq_mode="auto", full_check=False, auto_hi=42)
        self.assertNotEqual(self.encodes, [])


class TestSearch(unittest.TestCase):
    """The number of trials is limited by the width of the range, as many as halving needs."""

    def results(self, lo, hi, drops):
        for best in range(lo - 1, hi + 3):
            for drop in drops:
                for bend in (0.0, 0.05, 0.15):
                    calls = []

                    def measure(q):
                        calls.append(q)
                        x = best + 0.5 - q
                        return test_core.TestAutoCQ.trial(q, 99.0, 90 + x * drop - bend * max(0, -x) ** 2)
                    yield best, quality.bisect_search(measure, lo, hi, 93, 90), calls

    def test_limit_and_answer(self):
        for lo, hi, most in ((24, 36, 4), (20, 42, 5), (24, 42, 5), (1, 51, 6), (30, 31, 2)):
            self.assertEqual(quality.max_trials(lo, hi), most)
            for best, r, calls in self.results(lo, hi, (0.2, 0.4, 0.8)):
                with self.subTest(f"{lo}-{hi} {best}"):
                    self.assertEqual(calls[0], (lo + hi) // 2)
                    self.assertLessEqual(len(calls), most)
                    self.assertEqual((r.q, r.reached), (max(lo, min(hi, best)), best >= lo))
                    self.assertTrue(r.exact)

    def test_when_the_trials_run_out_the_answer_is_one_that_passed(self):
        """Far above the target at 30, so 36 is tried at once; then it turns out that 31 already fails."""
        for best in range(24, 36):
            calls = []

            def measure(q):
                calls.append(q)
                return test_core.TestAutoCQ.trial(q, 99.0, 99.0 if q <= best else 80.0)
            r = quality.bisect_search(measure, 24, 36, 93, 90)
            self.assertLessEqual(len(calls), 4)
            self.assertTrue(r.reached and r.q in calls and best - 2 <= r.q <= best, (best, calls, r.q))
            self.assertEqual(r.exact, r.q == best and best + 1 in calls)

    def test_start_from_the_history_stays_within_the_limit(self):
        for start in range(24, 37):
            for best in range(23, 38):
                calls = []

                def measure(q):
                    calls.append(q)
                    return test_core.TestAutoCQ.trial(q, 99.0, 90 + (best + 0.5 - q) * 0.4)
                r = quality.bisect_search(measure, 24, 36, 93, 90, window=(start, start))
                self.assertEqual((r.q, r.reached), (max(24, min(36, best)), best >= 24), (start, best, calls))
                self.assertLessEqual(len(calls), 4)


class TestOptionTable(unittest.TestCase):
    P = load_presets()

    def parse(self, *argv):
        return cli.options_from_args(cli.build_parser().parse_args(argv))

    def job(self, **state):
        return self.parse(*options.to_argv(dict(options.defaults({}), **state), self.P))

    def test_command_line(self):
        o = self.parse()
        self.assertEqual((o.cq_mode, o.manual_cq, o.auto_lo, o.auto_hi, o.measure_vmaf), ("preset", None, None, None, False))
        o = self.parse("--cq", "38", "--measure-vmaf")                       # a number alone means: by hand
        self.assertEqual((o.cq_mode, o.manual_cq, o.measure_vmaf), ("manual", 38, True))
        self.assertEqual(self.parse("--auto-cq").cq_mode, "auto")
        o = self.parse("--cq-mode", "auto", "--auto-lo", "20", "--auto-hi", "42")
        self.assertEqual((o.cq_mode, o.auto_lo, o.auto_hi), ("auto", 20, 42))
        with self.assertRaises(SystemExit):
            self.parse("--auto-cq", "--cq", "38")

    def test_menu_state(self):
        o = self.job(cq_mode="manual", manual_cq=38, measure_vmaf=True)
        self.assertEqual((o.cq_mode, o.manual_cq, o.measure_vmaf), ("manual", 38, True))
        o = self.job(cq_mode="auto", manual_cq=38, auto_hi_rel=13)
        self.assertEqual((o.cq_mode, o.manual_cq, o.auto_lo, o.auto_hi), ("auto", None, 24, 42))
        o = self.job(cq_mode="auto", mode="cpu")
        self.assertEqual((o.auto_lo, o.auto_hi), (21, 33))                   # each encoder keeps its own default
        self.assertEqual(self.job(cq_mode="auto", test_seconds=20).cq_mode, "preset")
        self.assertEqual(self.job(cq_mode="manual", manual_cq=38, test_seconds=20).manual_cq, 38)

    def test_choices_saved_by_older_versions(self):
        st = options.load_state({"menu": {"auto_cq": True, "auto_range_rel": [-7, 9]}})
        self.assertEqual((st["cq_mode"], st["auto_lo_rel"], st["auto_hi_rel"]), ("auto", -7, 9))
        self.assertEqual(options.load_state({"menu": {"auto_cq": False}})["cq_mode"], "preset")
        st = options.load_state({"menu": {"auto_cq": True, "cq_mode": "manual", "manual_cq": 38}})
        self.assertEqual((st["cq_mode"], st["manual_cq"]), ("manual", 38))
        kept = options.remembered(st)
        self.assertTrue({"cq_mode", "manual_cq", "auto_lo_rel", "auto_hi_rel", "measure_vmaf"} <= set(kept))

    def test_only_whole_numbers(self):
        o = options.BY_KEY["manual_cq"]
        self.assertTrue(options.valid(o, options.coerce(o, 38.0)))
        self.assertFalse(options.valid(o, options.coerce(o, 38.5)))

    def test_texts(self):
        show = lambda key, **kw: (lambda s: options.value_text(options.BY_KEY[key], s, options.context(s, self.P)))(
            dict(options.defaults({}), **kw))
        self.assertEqual((show("auto_lo_rel"), show("auto_hi_rel")), ("CQ 24", "CQ 36"))
        self.assertIn("没有填", show("manual_cq"))
        self.assertIn("手动 CQ 38", options.describe(dict(options.defaults({}), cq_mode="manual", manual_cq=38), self.P))

    def test_window(self):
        api, saved = gui.Api(), []
        self.addCleanup(api._outbox.put, None)
        api._s = app.Session({}, self.P, SimpleNamespace(), {}, save=saved.append)
        api._state = options.defaults({})
        self.assertNotIn("error", api.set_option("cq_mode", "manual"))
        view = api._view()["schema"]
        rows = {o["key"]: o for g in view["groups"] for o in g["options"]}
        self.assertTrue(rows["manual_cq"]["visible"] and rows["manual_cq"]["value"] is None and rows["manual_cq"]["custom"])
        self.assertIn("error", api.set_custom("manual_cq", ["38.5"]))
        self.assertIn("error", api.set_custom("manual_cq", [""]))
        self.assertNotIn("error", api.set_custom("manual_cq", ["38"]))
        self.assertNotIn("error", api.set_custom("auto_hi_rel", ["42"]))
        self.assertIn("error", api.set_custom("auto_hi_rel", ["42.5"]))
        self.assertEqual((saved[-1]["menu"]["manual_cq"], saved[-1]["menu"]["auto_hi_rel"]), (38, 13))


class TestMenuFlow(test_robust.TestMenu):
    def test_choosing_by_hand_asks_for_the_number(self):
        with mock.patch.object(test_robust.ScriptedUi, "numbers", lambda ui, *a: ui.answers.pop(0), create=True):
            m = self.drive("custom", "group:auto", "cq_mode", "manual", [38.0], menu.BACK, menu.BACK, menu.BACK)
        self.assertEqual((m.state["cq_mode"], m.state["manual_cq"]), ("manual", 38))


    def test_every_choice_and_every_number_can_be_set(self):
        """All rows of the menu, one after another: each offered value ends up in the settings."""
        with mock.patch.object(test_robust.ScriptedUi, "numbers", lambda ui, *a: ui.answers.pop(0), create=True), \
                mock.patch("builtins.print"):
            for mode in ("preset", "auto", "manual"):
                m = self.drive(menu.BACK)
                m.state.update(cq_mode=mode, manual_cq=30)
                for o in options.OPTIONS:
                    if o["type"] == "dir" or not o.get("menu", True) or not options.applies(o, m.state):
                        continue
                    before = dict(m.state)
                    answers = [([c["value"]], c["value"]) for c in options.choices_for(o, m.state, m.ctx())]
                    if o.get("custom"):
                        c, scale = o["custom"], o["custom"].get("scale", 1)
                        n = min(c["max"], c["min"] + 1)
                        want = n - m.ctx()["base"] if o["type"] == "qrel" else n * scale
                        answers.append((([menu.CUSTOM] if answers else []) + [[float(n)]], want))
                    for typed, want in answers:
                        with self.subTest(f"{mode} {o['key']} {typed}"):
                            m.state.update(before)
                            m.ui.answers = typed + ([[31.0]] if typed == ["manual"] else [])
                            m.edit(o)
                            self.assertEqual((m.state[o["key"]], m.ui.answers), (want, []))
                    m.state.update(before)


for _n in [n for n in dir(test_robust.TestMenu) if n.startswith("test_")]:
    setattr(TestMenuFlow, _n, None)


@unittest.skipUnless(test_ffmpeg.READY, "needs FFmpeg with libx264, libx265 and libvmaf")
class TestRealLimits(test_safety.Real):
    """The legal range is what the encoders really take."""

    def check(self, mode, codec, values):
        self.make("a.mp4", *test_ffmpeg.VIDEO, *test_ffmpeg.X264[:6])
        self.protect()
        for q in values:
            with self.subTest(q):
                self.out = self.root / f"{codec}{q}"
                r = self.compress(mode=mode, codec=codec, cq_mode="manual", manual_cq=q, larger="keep").results[0]
                self.assertIn(r.status, ("成功", "比原文件大"), r.notes)
                self.assertEqual(r.quality, q)
        self.assert_untouched()

    def test_x265(self):
        self.check("cpu", "hevc", (0, 20, 38, 51))

    def test_svt_av1(self):
        self.check("cpu", "av1", (1, 63))

    @unittest.skipUnless(GPU, "needs an NVIDIA card")
    def test_nvenc(self):
        self.check("gpu", "hevc", (1, 20, 38, 51))

    def test_vmaf_of_a_quick_test(self):
        self.make("a.mp4", *test_ffmpeg.VIDEO, *test_ffmpeg.X264[:6])
        r = self.compress(cq_mode="manual", manual_cq=20, measure_vmaf=True, test_seconds=1, larger="keep").results[0]
        rec = History(self.root / "logs").rows()[-1]
        self.assertGreater(rec["full_mean"], 80, r.notes)


if __name__ == "__main__":
    unittest.main()
