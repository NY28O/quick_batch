import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "batch-image" / "scripts"))

from batch_image.workbench import (
    create_candidate_snapshot,
    create_run_snapshot,
    load_candidate_snapshot,
    load_run_snapshot,
    record_artifact,
    scan_resources,
    validate_run_sources,
)


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.batch = self.root / "batch"
        for name, size in (("a.png", (3, 4)), ("b.png", (8, 2))):
            Image.new("RGBA", size, (10, 20, 30, 255)).save(self.source / name)
        self.selected = [{"id": "a", "path": "a.png", "prompt": "覆盖", "params": {"n": 2}},
                         {"id": "b", "path": "b.png"}]
        self.preset = {"name": "暖色家具", "prompt": "基础", "params": {
            "quality": "high", "model": "不要保存", "background": "transparent", "concurrency": 8,
        }}

    def freeze(self):
        return create_candidate_snapshot(self.source, self.selected, self.preset, self.batch)

    def run_snapshot(self, ids, model="m"):
        return create_run_snapshot(self.batch, ids, model, "transparent", {"max_concurrency": 2})

    def test_candidate_freezes_bytes_dimensions_and_effective_prompt_and_parameters(self):
        result = self.freeze()
        self.preset["params"]["quality"] = "low"
        self.selected[0]["params"]["n"] = 3
        self.assertEqual(load_candidate_snapshot(self.batch), result)
        self.assertEqual(list(self.batch.iterdir()), [self.batch / "candidate.json"])
        self.assertEqual(result["preset"], {"name": "暖色家具", "prompt": "基础",
                                           "params": {"quality": "high"}})
        self.assertEqual(result["selected"][0]["size"], {"width": 3, "height": 4})
        self.assertEqual(result["selected"][0]["sha256"],
                         hashlib.sha256((self.source / "a.png").read_bytes()).hexdigest())
        self.assertEqual([task["prompt"] for task in result["selected"]], ["覆盖", "基础"])
        self.assertEqual(result["selected"][0]["params"], {"quality": "high", "n": 2})
        with self.assertRaises(ValueError):
            self.freeze()
        self.assertEqual(load_candidate_snapshot(self.batch), result)

    def test_freeze_rejects_traversal_invalid_image_and_destination_in_source(self):
        self.selected[0]["path"] = "../source/a.png"
        with self.assertRaises(ValueError):
            self.freeze()
        self.selected[0]["path"] = "a.png"
        (self.source / "a.png").write_bytes(b"invalid")
        with self.assertRaises(ValueError):
            self.freeze()
        self.assertFalse(self.batch.exists())
        self.batch = self.source / "batch"
        self.selected.pop(0)
        with self.assertRaises(ValueError):
            self.freeze()
        self.assertFalse(self.batch.exists())

    def test_run_snapshots_are_independent_and_make_no_artifact_directories(self):
        self.freeze()
        first = self.run_snapshot(["a"])
        second = self.run_snapshot(["b"], model="other")
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertEqual(first["selected_ids"], ["a"])
        self.assertEqual(first["model"], "m")
        self.assertEqual(first["background"], "transparent")
        self.assertEqual(first["scheduler"], {"max_concurrency": 2})
        self.assertEqual(load_run_snapshot(self.batch, first["run_id"]), first)
        self.assertEqual(list((self.batch / "runs" / first["run_id"]).iterdir()),
                         [self.batch / "runs" / first["run_id"] / "run.json"])

    def test_run_rejects_changed_selected_source_and_invalid_selection(self):
        self.freeze()
        first = self.run_snapshot(["a"])
        Image.new("RGBA", (3, 4), (20, 10, 11, 255)).save(self.source / "a.png")
        with self.assertRaises(ValueError):
            validate_run_sources(self.batch, first["run_id"])
        for ids in (["a"], [], ["missing"], ["b", "b"]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                self.run_snapshot(ids)
        self.assertEqual(len(list((self.batch / "runs").iterdir())), 1)
        self.run_snapshot(["b"])

    def artifact(self):
        self.freeze()
        run = self.run_snapshot(["a"])
        path = self.batch / "runs" / run["run_id"] / "raw" / "one.png"
        return run, path

    def test_register_existing_artifact_without_creating_directories_or_duplicates(self):
        run, artifact = self.artifact()
        source = {"task_id": "a", "run_id": run["run_id"]}
        with self.assertRaises((ValueError, OSError)):
            record_artifact(self.batch, "raw", artifact, source)
        self.assertFalse(artifact.parent.exists())
        artifact.parent.mkdir()
        artifact.write_bytes(b"abc")
        record = record_artifact(self.batch, "raw", artifact, source)
        self.assertEqual(record["size"], 3)
        self.assertEqual(record_artifact(self.batch, "raw", artifact, source), record)
        self.assertEqual(scan_resources(self.batch)["by_kind"]["raw"], {"count": 1, "bytes": 3})
        artifact.unlink()
        self.assertEqual(scan_resources(self.batch)["items"][0]["status"], "missing")

    def test_rejects_source_and_detects_same_bytes_replacement(self):
        run, artifact = self.artifact()
        source = {"task_id": "a", "run_id": run["run_id"]}
        for path in (self.source / "a.png", self.batch / "candidate.json"):
            with self.assertRaises(ValueError):
                record_artifact(self.batch, "raw", path, source)
        artifact.parent.mkdir()
        artifact.write_bytes(b"abc")
        record_artifact(self.batch, "raw", artifact, source)
        replacement = artifact.with_name("replacement.png")
        replacement.write_bytes(b"abc")
        replacement.replace(artifact)
        self.assertEqual(scan_resources(self.batch)["items"][0]["status"], "replaced")
        self.assertEqual(scan_resources(self.batch)["total_bytes"], 0)

    def test_artifact_parent_symlink_is_rejected(self):
        run, artifact = self.artifact()
        target = self.root / "elsewhere"
        target.mkdir()
        (target / "one.png").write_bytes(b"abc")
        if os.name == "nt":
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "New-Item -ItemType Junction -Path $env:QB_TEST_LINK "
                 "-Target $env:QB_TEST_TARGET -ErrorAction Stop | Out-Null"],
                env={**os.environ, "QB_TEST_LINK": str(artifact.parent), "QB_TEST_TARGET": str(target)},
                capture_output=True, timeout=10,
            )
            if result.returncode:
                self.skipTest("系统不允许创建测试目录连接点")
        else:
            try:
                artifact.parent.symlink_to(target, target_is_directory=True)
            except OSError as exc:
                self.skipTest(str(exc))
        with self.assertRaises(ValueError):
            record_artifact(self.batch, "raw", artifact, {"run_id": run["run_id"], "task_id": "a"})


if __name__ == "__main__":
    unittest.main()
