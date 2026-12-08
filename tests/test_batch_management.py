import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "batch-image" / "scripts"))

from batch_image import workbench
from batch_image.capabilities import save_probe
from batch_image.runner import batch_lock


class BatchManagementTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name).resolve()
        self.batches = self.workspace / "batches"
        self.source = self.workspace / "source"
        self.source.mkdir()
        Image.new("RGB", (2, 2)).save(self.source / "image.png")

    def freeze(self, name):
        batch = self.batches / name
        workbench.create_candidate_snapshot(
            self.source, [{"id": "one", "path": "image.png"}],
            {"name": "模板", "prompt": "prompt"}, batch,
        )
        return batch

    def legacy(self, name):
        batch = self.freeze(name)
        candidate = batch / "candidate.json"
        data = json.loads(candidate.read_text(encoding="utf-8"))
        data.pop("created_local", None)
        candidate.write_text(json.dumps(data), encoding="utf-8")
        return batch

    def test_new_batch_title_stays_at_persisted_creation_after_first_send(self):
        batch = self.freeze("20000101-123456-a1b2c3d4")
        snapshot = workbench.load_candidate_snapshot(batch)
        self.assertRegex(snapshot.get("created_local", ""), r"^20\d\d-\d\d-\d\d \d\d:\d\d:\d\d$")
        label = workbench.list_batch_choices(self.workspace)[0][2]
        self.assertEqual(label, f"模板 · {snapshot['created_local']}")
        (batch / "first-send.json").write_text('{"at":1760000000,"local_date":"2025-10-09"}')
        self.assertEqual(workbench.first_batch_send(batch)[1], "2025-10-09")
        self.assertEqual(workbench.list_batch_choices(self.workspace)[0][2], label)

    def test_legacy_batch_prefers_timestamped_folder_and_otherwise_ignores_folder_mtime(self):
        legacy = self.legacy("20240229-123456-a1b2c3d4")
        fallback = self.legacy("custom")
        labels = {path: label for path, _, label, _ in workbench.list_batch_choices(self.workspace)}
        self.assertEqual(labels[legacy], "模板 · 2024-02-29 12:34:56")
        self.assertRegex(labels[fallback], r"^模板 · \d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        os.utime(fallback, (1700000000, 1700000000))
        self.assertEqual({path: label for path, _, label, _ in workbench.list_batch_choices(self.workspace)}, labels)

    def test_recycle_only_moves_valid_batch_and_leaves_external_files(self):
        batch = self.freeze("20240229-123456-a1b2c3d4")
        external = self.workspace / "export.png"
        external.write_bytes(b"export")
        recycled = self.workspace / "recycled"

        def fake_recycle(path):
            path.rename(recycled)
            return True

        with workbench.batch_operation(batch):
            with self.assertRaisesRegex(ValueError, "正在使用|另一个进程"):
                workbench.recycle_workbench_batch(self.workspace, batch, fake_recycle)
        self.assertTrue(batch.exists())
        workbench.recycle_workbench_batch(self.workspace, batch, fake_recycle)
        self.assertFalse(batch.exists())
        self.assertTrue((recycled / "candidate.json").is_file())
        self.assertTrue((self.source / "image.png").is_file())
        self.assertEqual(external.read_bytes(), b"export")

    def test_recycle_refuses_invalid_unmanaged_and_protected_paths(self):
        batch = self.freeze("20240229-123456-a1b2c3d4")
        invalid = self.batches / "20240229-123457-a1b2c3d4"
        invalid.mkdir()
        unmanaged = self.batches / "manual"
        unmanaged.mkdir()
        (unmanaged / "candidate.json").write_bytes((batch / "candidate.json").read_bytes())
        unknown_child = batch / "personal.txt"
        unknown_child.write_text("keep")
        for path in (self.workspace, self.batches, self.source, invalid, unmanaged, batch):
            with self.subTest(path=path), self.assertRaises((ValueError, OSError)):
                workbench.recycle_workbench_batch(self.workspace, path, lambda _: self.fail("unsafe move"))

    def test_recycle_failure_keeps_batch(self):
        batch = self.freeze("20240229-123456-a1b2c3d4")
        with self.assertRaisesRegex(OSError, "回收站"):
            workbench.recycle_workbench_batch(self.workspace, batch, lambda _: False)
        self.assertTrue((batch / "candidate.json").is_file())
        with workbench.batch_operation(batch):
            self.assertTrue(batch.is_dir())

    def test_recycle_refuses_when_another_batch_candidate_cannot_be_verified(self):
        batch = self.freeze("20240229-123456-a1b2c3d4")
        other = self.freeze("20240229-123457-a1b2c3d4")
        (other / "candidate.json").write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "无法核对"):
            workbench.recycle_workbench_batch(
                self.workspace, batch, lambda _: self.fail("unverified source paths"))
        self.assertTrue(batch.is_dir())

    def test_recycle_rejects_legacy_lock(self):
        batch = self.freeze("20240229-123456-a1b2c3d4")
        with batch_lock(batch):
            with self.assertRaisesRegex(ValueError, "另一个进程"):
                workbench.recycle_workbench_batch(self.workspace, batch, lambda _: self.fail("busy batch"))

    def test_recycle_accepts_run_outputs_and_single_image_probe(self):
        batch = self.freeze("20240229-123456-a1b2c3d4")
        save_probe(batch, {"model": "example", "task_id": "one"})
        run_id = workbench.create_run_snapshot(batch, ["one"], "m", "opaque", {})["run_id"]
        run = batch / "runs" / run_id
        raw = run / "raw" / "one"
        raw.mkdir(parents=True)
        (raw / "001.png").write_bytes(b"raw")
        compare = run / "compare" / "one"
        compare.mkdir(parents=True)
        (compare / "001-深色__2.png").write_bytes(b"compare")
        destination = self.workspace / "trash"
        workbench.recycle_workbench_batch(self.workspace, batch, lambda path: path.rename(destination))
        self.assertEqual((destination / "runs" / run_id / "raw" / "one" / "001.png").read_bytes(), b"raw")
        self.assertEqual((destination / "runs" / run_id / "compare" / "one" / "001-深色__2.png").read_bytes(),
                         b"compare")
        self.assertEqual(len(list((destination / "probes").glob("*.json"))), 1)

    def test_recycle_refuses_foreign_run_and_nested_file(self):
        batch = self.freeze("20240229-123456-a1b2c3d4")
        run_id = workbench.create_run_snapshot(batch, ["one"], "m", "opaque", {})["run_id"]
        raw = batch / "runs" / run_id / "raw" / "one"
        raw.mkdir(parents=True)
        foreign_file = raw / "personal.txt"
        foreign_file.write_bytes(b"keep")
        with self.assertRaisesRegex(ValueError, "未知"):
            workbench.recycle_workbench_batch(self.workspace, batch, lambda _: self.fail("unknown file"))
        self.assertEqual(foreign_file.read_bytes(), b"keep")
        foreign_file.unlink()
        (batch / "runs" / "other-project").mkdir()
        with self.assertRaisesRegex(ValueError, "未知"):
            workbench.recycle_workbench_batch(self.workspace, batch, lambda _: self.fail("unknown run"))


if __name__ == "__main__":
    unittest.main()
