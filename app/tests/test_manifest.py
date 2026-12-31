"""The record of finished files: where it lives, taking over old ones, damaged and unreadable ones."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_robust
from vidpack.core import manifest as manifest_module, pipeline
from vidpack.core.manifest import CHECK_FAILED, DISCARDED_LARGER, DONE, MANIFEST_NAME, Manifest


def entry(finished="2026-01-01T00:00:00", output="x.mp4", **kw):
    return dict({"size": 1, "mtime_ns": 1, "output": output, "status": DONE, "settings": "k", "finished": finished}, **kw)


class TestRuns(test_robust.Batch):
    """Whole runs with fake encodes. self.logs is a temporary folder."""

    def lists(self):
        return self.logs / "manifests"

    def files(self, folder=None):
        folder = folder or self.lists()
        return sorted(p.name for p in folder.iterdir() if p.is_file()) if folder.is_dir() else []

    def make_old(self):
        """An output folder as earlier versions left it: the record lies next to the videos."""
        self.two()
        self.compress()
        new, = self.lists().glob("*.json")
        data = json.loads(new.read_text(encoding="utf-8"))
        data.pop("folder")
        new.unlink()
        self.old = self.out / MANIFEST_NAME
        self.old.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        return self.old.read_bytes()

    def skipped(self, **kw):
        return [r.status for r in self.compress(**kw).results]

    def test_only_videos_in_the_output_folder(self):
        self.two()
        s = self.compress()
        self.assertEqual({p.name for p in self.out.iterdir()}, {r.out_name for r in s.results})
        name, = self.files()
        self.assertRegex(name, r"^out_[0-9a-f]{12}\.json$")
        data = json.loads((self.lists() / name).read_text(encoding="utf-8"))
        self.assertEqual((Path(data["folder"]), len(data["entries"])), (Path(os.path.realpath(self.out)), 2))
        self.assertEqual(self.skipped(), ["跳过", "跳过"])

    def test_old_record_is_taken_over(self):
        old = self.make_old()
        videos = {p.name: p.read_bytes() for p in self.out.glob("*.mp4")}
        self.assertEqual(self.skipped(), ["跳过", "跳过"])
        self.assertEqual({p.name: p.read_bytes() for p in self.out.iterdir()}, videos)
        backup, = (self.lists() / "migrated").iterdir()
        self.assertEqual(backup.read_bytes(), old)
        self.assertEqual(self.entries(), json.loads(old)["entries"])
        self.assertEqual(self.skipped(), ["跳过", "跳过"])

    def test_preview_quick_test_and_prediction_move_nothing(self):
        old = self.make_old()
        before = sorted(p.name for p in self.out.iterdir())
        self.assertEqual(len(self.compress(plan_only=True).skipped), 2)
        self.compress(dry_run=True)
        self.compress(test_seconds=20)
        self.run_it()
        self.assertEqual(self.old.read_bytes(), old)
        self.assertEqual(sorted(p.name for p in self.out.iterdir() if "_test" not in p.name), before)
        self.assertFalse(list(self.logs.glob("manifests/**/*.json")))

    def test_quick_test_leaves_no_record_even_when_rejected(self):
        self.two()
        with mock.patch.object(pipeline.BatchRunner, "_verify", lambda *a: ["bad"]):
            s = self.compress(test_seconds=20)
        self.assertEqual({r.status for r in s.results}, {pipeline.ST_CHECK}, s.results)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.skipped(), ["成功", "成功"])

    def test_failed_migration_keeps_the_old_file(self):
        real_replace, real_save = os.replace, Manifest.save

        def no_backup(a, b):
            if "migrated" in str(b):
                raise OSError("no backup")
            return real_replace(a, b)

        def loses_one(m):
            real_save(m)
            data = json.loads(m.path.read_text(encoding="utf-8"))
            data["entries"].popitem()
            m.path.write_text(json.dumps(data), encoding="utf-8")
        old = self.make_old()
        for what, patch in {
            "not written": mock.patch.object(Manifest, "save", side_effect=OSError("disk full")),
            "incomplete": mock.patch.object(Manifest, "save", loses_one),
            "no backup": mock.patch.object(manifest_module.os, "replace", no_backup),
        }.items():
            with self.subTest(what):
                self.log.clear()
                with patch:
                    self.assertEqual(self.skipped(), ["跳过", "跳过"])
                self.assertEqual(self.old.read_bytes(), old)
                self.assertTrue([m for m in self.log if "旧的完成记录没能移到" in m])
                self.assertEqual([p.name for p in self.out.iterdir() if p.suffix != ".mp4"], [MANIFEST_NAME])
        self.assertEqual(self.skipped(), ["跳过", "跳过"])                    # the next run finishes it
        self.assertFalse(self.old.exists())

    def test_locked_old_file_gives_one_backup_only(self):
        self.make_old()
        real = Path.unlink

        def unlink(p, *a, **k):
            if p.name == MANIFEST_NAME:
                raise PermissionError("locked")
            return real(p, *a, **k)
        with mock.patch.object(Path, "unlink", unlink):
            self.skipped(), self.skipped()
        self.assertTrue(self.old.exists())
        self.assertEqual(len(self.files(self.lists() / "migrated")), 1)

    def test_videos_without_a_record_are_pointed_out(self):
        def told():
            return [e for e in self.compress(plan_only=True).messages if "没有找到压缩记录" in e.message]
        self.two()
        self.assertFalse(told())
        self.compress(test_seconds=20)
        self.assertFalse(told())                        # quick tests are no finished videos
        self.compress()
        self.assertFalse(told())
        moved = self.root / "renamed"
        self.out.rename(moved)
        self.out = moved
        self.assertTrue(told())

    def test_damaged_record_is_renamed_by_the_run_not_by_the_preview(self):
        self.two()
        self.compress()
        path, = self.lists().glob("*.json")
        path.write_bytes(b"{")
        plan = self.compress(plan_only=True)
        self.assertTrue([e for e in plan.messages if "已损坏" in e.message])
        self.assertEqual((self.files(), path.read_bytes()), ([path.name], b"{"))
        self.compress()
        broken, = self.lists().glob("*.broken_*.json")
        self.assertEqual(broken.read_bytes(), b"{")
        self.assertEqual(len(self.entries()), 2)
        self.assertFalse([p for p in self.out.iterdir() if p.suffix != ".mp4"])


for _n in [n for n in dir(test_robust.Batch) if n.startswith("test_")]:
    if _n not in vars(TestRuns):
        setattr(TestRuns, _n, None)


class TestList(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="vidpack_list_"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.lists = self.root / "logs" / "manifests"

    def folder(self, *parts):
        d = self.root.joinpath(*parts)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def old(self, d, entries):
        (d / MANIFEST_NAME).write_text(json.dumps({"version": 1, "entries": entries}), encoding="utf-8")

    def test_same_name_in_two_places(self):
        a, b = self.folder("one", "out"), self.folder("two", "out")
        Manifest(a, self.lists).record("x.mov", 1, 1, "x.mp4", DONE, "k")
        self.assertEqual(Manifest(b, self.lists).entries, {})
        Manifest(b, self.lists).record("y.mov", 1, 1, "y.mp4", DONE, "k")
        self.assertEqual((list(Manifest(a, self.lists).entries), list(Manifest(b, self.lists).entries)), (["x.mov"], ["y.mov"]))

    def test_other_spellings_of_the_folder(self):
        d = self.folder("Some", "Out")
        Manifest(d, self.lists).record("x.mov", 1, 1, "x.mp4", DONE, "k")
        for p in (Path(str(d).upper()), Path(str(d).lower()), d / ".." / "Out"):
            with self.subTest(p):
                self.assertIn("x.mov", Manifest(p, self.lists).entries)

    def test_network_path_to_the_same_folder(self):
        d = self.folder("Out")
        share = Path(f"//localhost/{d.drive[0]}$") / d.relative_to(d.anchor)
        try:
            if not share.is_dir():
                raise OSError
        except OSError:
            self.skipTest("no administrative share here")
        Manifest(d, self.lists).record("x.mov", 1, 1, "x.mp4", DONE, "k")
        self.assertIn("x.mov", Manifest(share, self.lists).entries)
        Manifest(share, self.lists).record("y.mov", 1, 1, "y.mp4", DONE, "k")
        self.assertEqual(set(Manifest(d, self.lists).entries), {"x.mov", "y.mov"})
        self.assertEqual(len(list(self.lists.glob("*.json"))), 1)

    def test_newer_entry_wins(self):
        d = self.folder("out")
        m = Manifest(d, self.lists)
        m.entries = {"a": entry("2026-01-02T00:00:00", "new"), "b": entry("2026-01-01T00:00:00", "new"),
                     "c": entry(output="new"), "same": entry(output="new")}
        m.save()
        self.old(d, {"a": entry("2026-01-01T00:00:00", "old"), "b": entry("2026-01-03T00:00:00", "old"),
                     "d": entry(output="old", status=CHECK_FAILED, reason="r"), "same": entry(output="old")})
        want = {"a": "new", "b": "old", "c": "new", "d": "old", "same": "new"}
        m = Manifest(d, self.lists)
        self.assertEqual({k: e["output"] for k, e in m.entries.items()}, want)
        self.assertEqual(m.prepare(), [])
        self.assertEqual({k: e["output"] for k, e in Manifest(d, self.lists).entries.items()}, want)
        self.assertEqual(m.entries["d"]["reason"], "r")
        self.assertEqual(list(d.iterdir()), [])

    def test_damaged_files_are_kept_under_another_name(self):
        for where in ("new", "old"):
            for data in (b"\xff\xfe{\x00", b"[]", b'{"entries": null}', b'{"entries": {"a": 1}}', b"{"):
                with self.subTest(where=where, data=data):
                    d = Path(tempfile.mkdtemp(dir=self.root))
                    path = d / MANIFEST_NAME if where == "old" else Manifest(d, self.lists).path
                    self.lists.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                    m = Manifest(d, self.lists)
                    self.assertEqual((m.entries, "已损坏" in m.problem, path.read_bytes()), ({}, True, data))
                    self.assertIn("broken", " ".join(m.prepare()))
                    kept, = self.lists.glob(f"{m.path.stem}.broken_*.json")
                    self.assertEqual((kept.read_bytes(), list(d.iterdir()), path.exists()), (data, [], False))

    def test_unreadable_files_stop_and_stay(self):
        for where in ("new", "old"):
            with self.subTest(where):
                d = self.folder(where)
                path = d / MANIFEST_NAME if where == "old" else Manifest(d, self.lists).path
                self.lists.mkdir(parents=True, exist_ok=True)
                path.write_text('{"entries": {}}')
                with mock.patch.object(Path, "read_bytes", side_effect=PermissionError("locked")):
                    self.assertRaises(RuntimeError, Manifest, d, self.lists)
                self.assertEqual(path.read_text(), '{"entries": {}}')

    def test_strange_folder_names(self):
        for name in ("成片 2026", "a" * 200, "x.y.", ""):
            with self.subTest(name):
                p = Manifest(self.root / name if name else Path(self.root.anchor), self.lists).path
                self.assertLess(len(p.name), 90)
                self.assertEqual(p.suffix, ".json")

    def test_discarded_stays_done(self):
        d = self.folder("out")
        Manifest(d, self.lists).record("b.mov", 1, 1, "b.mp4", DISCARDED_LARGER, "k")
        self.assertIsNotNone(Manifest(d, self.lists).is_done("b.mov", 1, 1, d))


if __name__ == "__main__":
    unittest.main()
