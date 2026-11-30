import hashlib
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "batch-image" / "scripts"))

from batch_image.runner import Batch


def discover(*args, **kwargs):
    try:
        from batch_image.catalog import discover_batches
    except ModuleNotFoundError as exc:
        if exc.name != "batch_image.catalog":
            raise
        raise AssertionError("尚未实现批次发现") from exc
    return discover_batches(*args, **kwargs)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.runs = self.root / "runs"
        self.runs.mkdir()

    def make_batch(self, path, rows=None):
        batch = Batch(path)
        if rows is None:
            rows = [("22-1", "done", b"metadata scan accepts even non-image data")]
        tasks = [{"id": task_id} for task_id, _, _ in rows]
        batch.init({"batch_dir": str(path), "requests": tasks, "concurrency": 4})
        for task, (_, state, payload) in zip(tasks, rows):
            if payload is None:
                continue
            directory = batch.images / task["id"]
            directory.mkdir()
            image = directory / "001.png"
            image.write_bytes(payload)
            batch.set(task, state, outputs=[{
                "path": image.relative_to(path).as_posix(),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }])
        return batch

    def test_discovers_nested_batches_but_does_not_descend_into_batches_or_exports(self):
        wanted = self.make_batch(self.runs / "wrappers" / "review-22-31")
        inner = self.make_batch(wanted.folder / "unrelated" / "never-list")
        export = self.runs / "other-name"
        export.mkdir()
        (export / "export.json").write_text("{}", encoding="utf-8")
        nested_export = self.make_batch(export / "never-list")
        external = self.make_batch(self.root / "other-run")
        self.make_batch(self.root / "do-not-scan")
        self.assertEqual([row.path for row in discover(self.runs).batches], [wanted.folder])
        visible = discover(self.runs, (wanted.folder, external.folder, external.folder))
        self.assertEqual({row.path for row in visible.batches}, {wanted.folder, external.folder})
        self.assertEqual(len(visible.batches), 2)
        self.assertEqual(visible.skipped, 0)
        self.assertTrue(inner.snapshot.is_file() and nested_export.snapshot.is_file())

    def test_uses_friendly_labels_for_known_runs_and_latest_modified_first(self):
        smoke = self.make_batch(self.runs / "gateway-smoke-20261130-105430" / "parallel")
        stress = self.make_batch(self.runs / "prop-edit-100-groups-22-31-20261130"
                                 / "throughput" / "stage-03-c24" / "batch")
        for batch, mtime in [(smoke, 1000), (stress, 2000)]:
            for path in (batch.folder, batch.snapshot, batch.states / "22-1.json",
                         batch.images / "22-1" / "001.png"):
                os.utime(path, (mtime, mtime))
        found = discover(self.runs)
        self.assertEqual([(item.path, item.name, item.modified) for item in found.batches], [
            (stress.folder, "改图压测 阶段 03 · 24 路", 2000.0),
            (smoke.folder, "网关试跑 并行", 1000.0),
        ])

    def test_indexes_only_recorded_files_without_reading_image_contents(self):
        batch = self.make_batch(self.runs / "custom project", [
            ("22-1", "done", b"first"), ("heading", "uncertain", b"second"),
            ("untouched", "pending", None),
        ])
        (batch.images / "22-1" / "999.png").write_bytes(b"not in the state")
        (batch.images / "22-1" / "001.png").write_bytes(b"still not hashed")
        original_open = Path.open

        def never_open_image(path, *args, **kwargs):
            if path.suffix.lower() == ".png":
                self.fail("自动发现尝试打开图片正文")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", never_open_image):
            found = discover(self.runs)
        self.assertEqual(found.skipped, 0)
        [row] = found.batches
        self.assertEqual(row.name, "custom project")
        self.assertEqual([(item.batch, item.task_id, item.group, item.source, item.relative,
                           item.sha256, item.state) for item in row.images], [
            (batch.folder, "22-1", 22, batch.folder / "images/22-1/001.png", "images/22-1/001.png",
             hashlib.sha256(b"first").hexdigest(), "done"),
            (batch.folder, "heading", None, batch.folder / "images/heading/001.png",
             "images/heading/001.png", hashlib.sha256(b"second").hexdigest(), "uncertain"),
        ])

    def test_corrupt_and_unreadable_entries_do_not_hide_other_images_or_batches(self):
        damaged = self.make_batch(self.runs / "damaged", [
            ("15-1", "done", b"ok"), ("15-2", "done", b"bad state"),
            ("15-3", "done", b"invalid outputs"), ("15-4", "done", b"missing image"),
        ])
        self.make_batch(self.runs / "intact")
        malformed = self.runs / "malformed"
        malformed.mkdir()
        (malformed / "snapshot.json").write_text("[]", encoding="utf-8")
        (damaged.states / "15-2.json").write_text("[]", encoding="utf-8")
        record = damaged.states / "15-3.json"
        state = json.loads(record.read_text("utf-8"))
        state["outputs"] = [
            {"path": "../outside.png", "sha256": "a" * 64},
            {"path": "images/15-3/001.png", "sha256": "wrong"},
        ]
        record.write_text(json.dumps(state), encoding="utf-8")
        (damaged.images / "15-4" / "001.png").unlink()
        denied = self.runs / "unreadable"
        denied.mkdir()
        original_iterdir = Path.iterdir

        def deny(path):
            if path == denied:
                raise PermissionError("fixture")
            return original_iterdir(path)

        with patch.object(Path, "iterdir", deny):
            found = discover(self.runs)
        self.assertEqual({batch.name: len(batch.images) for batch in found.batches},
                         {"damaged": 1, "intact": 1})
        self.assertEqual(found.skipped, 6)

    def test_symlinks_to_batch_and_recorded_image_are_not_followed(self):
        outside = self.make_batch(self.root / "outside")
        batch = self.make_batch(self.runs / "inside")
        (batch.images / "22-1" / "001.png").unlink()
        junction = self.runs / "linked"
        try:
            junction.symlink_to(outside.folder, target_is_directory=True)
            (batch.images / "22-1" / "001.png").symlink_to(outside.images / "22-1" / "001.png")
        except OSError as exc:
            self.skipTest(str(exc))
        found = discover(self.runs)
        self.assertEqual([row.path for row in found.batches], [batch.folder])
        self.assertEqual(len(found.batches[0].images), 0)
        self.assertEqual(found.skipped, 2)

    @unittest.skipUnless(os.name == "nt", "Windows 目录连接点测试")
    def test_windows_junction_to_batch_is_not_followed(self):
        outside = self.make_batch(self.root / "outside")
        linked = self.runs / "linked"
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "New-Item -ItemType Junction -Path $env:CATALOG_TEST_LINK "
             "-Target $env:CATALOG_TEST_TARGET -ErrorAction Stop | Out-Null"],
            env={**os.environ, "CATALOG_TEST_LINK": str(linked),
                 "CATALOG_TEST_TARGET": str(outside.folder)},
            capture_output=True, timeout=15,
        )
        if result.returncode:
            self.skipTest("系统不允许创建测试目录连接点")
        found = discover(self.runs, (linked,))
        self.assertEqual(found.batches, ())
        self.assertEqual(found.skipped, 2)

    def test_missing_runs_can_be_opened_without_creating_it(self):
        missing = self.root / "missing-runs"
        found = discover(missing)
        self.assertEqual((len(found.batches), found.skipped), (0, 0))
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
