import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "skills/batch-image/scripts/batch.py"
sys.path.insert(0, str(SCRIPT.parent))

from batch_image.export import export_results
from batch_image.runner import Batch, canonical, sha, write_json

IMAGE = b"\x89PNG\r\n\x1a\n"


class ExportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.out = self.root / "selected"

    def make_batch(self, name, jobs):
        batch = Batch(self.root / name)
        tasks = [{"id": job_id} for job_id, _, _ in jobs]
        batch.init({"batch_dir": str(batch.folder), "concurrency": 1, "requests": tasks})
        for task, (_, state, files) in zip(tasks, jobs):
            if not files:
                continue
            task_folder = batch.images / task["id"]
            task_folder.mkdir()
            outputs = []
            for index, image in enumerate(files, 1):
                file = task_folder / f"{index:03}.png"
                file.write_bytes(image)
                outputs.append({"path": file.relative_to(batch.folder).as_posix(),
                                "sha256": hashlib.sha256(image).hexdigest()})
            batch.set(task, state, outputs=outputs)
        return batch.folder

    def cli(self, *args, exit_code=0):
        completed = subprocess.run([sys.executable, "-B", str(SCRIPT), *map(str, args)],
                                   capture_output=True, encoding="utf-8", timeout=10, env={"PYTHONIOENCODING": "utf-8"})
        self.assertEqual(completed.returncode, exit_code, completed.stderr + completed.stdout)
        return completed.stdout

    def test_groups_flatten_multiple_batches_partial_outputs_and_collisions(self):
        a = self.make_batch("a", [("21-1", "done", [IMAGE + b"other"]),
                                  ("22-1", "done", [IMAGE + b"a", IMAGE + b"b"]),
                                  ("23-1", "pending", [])])
        b = self.make_batch("b", [("22-1", "uncertain", [IMAGE + b"c"]),
                                  ("24-5", "done", [IMAGE + b"d"])])
        argv = ("export", a, b, "--groups", "22", "23", "--output-dir", self.out)
        preview = json.loads(self.cli(*argv, "--preview"))
        self.assertFalse(self.out.exists())
        report = json.loads(self.cli(*argv))
        self.assertEqual((preview["selected_requests"], report["selected_requests"]), (3, 3))
        self.assertEqual(report["copied_images"], 3)
        self.assertEqual(len(report["without_images"]), 1)
        self.assertEqual({item.read_bytes() for item in self.out.glob("*.png")},
                         {IMAGE + b"a", IMAGE + b"b", IMAGE + b"c"})
        self.assertEqual({item.name for item in self.out.glob("*.png")},
                         {"22-1__001.png", "22-1__002.png", "22-1__001__2.png"})
        gallery = (self.out / "index.html").read_text("utf-8")
        self.assertIn('src="22-1__001__2.png"', gallery)
        self.assertEqual((a / "images/22-1/001.png").read_bytes(), IMAGE + b"a")
        self.cli(*argv, exit_code=2)

    def test_range_is_one_based_and_unverified_files_stay_out(self):
        batch = self.make_batch("batch", [("x", "done", [IMAGE + b"first"]),
                                         ("y", "done", [IMAGE + b"second"]),
                                         ("z", "done", [IMAGE + b"third"])])
        (batch / "images/z/001.png").write_bytes(IMAGE + b"changed")
        self.cli("export", batch, "--range", "2", "4", "--output-dir", self.out, exit_code=2)
        self.assertFalse(self.out.exists())
        result = json.loads(self.cli("export", batch, "--range", "2", "3",
                                     "--output-dir", self.out))
        self.assertEqual(result["copied_images"], 1)
        self.assertEqual(result["skipped_images"][0]["reason"], "hash_mismatch")
        self.assertEqual((self.out / "y__001.png").read_bytes(), IMAGE + b"second")
        self.assertFalse((self.out / "x__001.png").exists())

    def test_invalid_source_path_does_not_escape_batch(self):
        batch = self.make_batch("batch", [("x", "done", [IMAGE])])
        outside = self.root / "outside.png"
        outside.write_bytes(IMAGE)
        status = batch / "requests/x.json"
        row = json.loads(status.read_text("utf-8"))
        row["outputs"][0]["path"] = "../outside.png"
        status.write_text(json.dumps(row), encoding="utf-8")
        result = json.loads(self.cli("export", batch, "--ids", "x", "--output-dir", self.out, exit_code=1))
        self.assertEqual(result["skipped_images"][0]["reason"], "invalid_output_record")
        self.assertFalse(self.out.exists())

    def test_no_gallery_copies_without_creating_thumbnails_or_html(self):
        batch = self.make_batch("batch", [("a", "done", [IMAGE])])
        result = json.loads(self.cli("export", batch, "--all", "--output-dir", self.out, "--no-gallery"))
        self.assertEqual(result["copied_images"], 1)
        self.assertTrue((self.out / "a__001.png").is_file())
        self.assertTrue((self.out / "export.json").is_file())
        self.assertFalse((self.out / "index.html").exists())
        self.assertFalse((self.out / "thumbnails").exists())

    def test_thumbnail_is_separate_and_gallery_links_to_the_original(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is not installed")
        from io import BytesIO

        buf = BytesIO()
        Image.new("RGBA", (480, 320), (100, 130, 180, 90)).save(buf, format="PNG")
        batch = self.make_batch("batch", [("cover", "done", [buf.getvalue()])])
        result = json.loads(self.cli("export", batch, "--all", "--output-dir", self.out, "--thumbnails"))
        thumb = self.out / "thumbnails/cover__001.png"
        with Image.open(thumb) as image:
            self.assertEqual(image.size, (240, 160))
            self.assertEqual(image.getchannel("A").getextrema(), (90, 90))
        self.assertEqual((self.out / "cover__001.png").read_bytes(), buf.getvalue())
        self.assertEqual(result["thumbnail_images"], 1)
        html = (self.out / "index.html").read_text("utf-8")
        self.assertIn('href="cover__001.png"', html)
        self.assertIn('src="thumbnails/cover__001.png"', html)

    def exact(self, batches, selected, preview=False):
        return export_results(SimpleNamespace(batches=batches, selected_images=selected,
                                                preview=preview, output_dir=self.out,
                                                range=None, groups=None, ids=None, no_gallery=True))

    @staticmethod
    def choose(batch, task, n=1):
        source = f"images/{task}/{n:03}.png"
        return batch, task, source, hashlib.sha256((batch / source).read_bytes()).hexdigest()

    def test_exact_selects_only_requested_ordinal_from_requested_batch(self):
        a = self.make_batch("a", [("22-1", "done", [IMAGE + b"a1", IMAGE + b"a2"])])
        b = self.make_batch("b", [("22-1", "done", [IMAGE + b"a1", IMAGE + b"a2"])])
        recorded = Batch(a).get({"id": "22-1"})["outputs"]
        Batch(a).set({"id": "22-1"}, "done", outputs=[*recorded, recorded[1]])
        picked = {self.choose(a, "22-1", 2)}
        preview = self.exact([a, b], picked, preview=True)
        self.assertEqual(preview["selected_requests"], 1)
        self.assertEqual(preview["available_images"], 1)
        self.assertFalse(self.out.exists())
        report = self.exact([a, b], picked)
        self.assertEqual(report["copied_images"], 1)
        self.assertEqual(report["skipped_images"], [])
        self.assertEqual(report["without_images"], [])
        self.assertEqual([(row["batch"], row["source"]) for row in report["files"]],
                         [(str(a), "images/22-1/002.png")])
        self.assertEqual((self.out / "22-1__002.png").read_bytes(), IMAGE + b"a2")

    def test_exact_reports_appearing_changed_and_missing_images_without_copying(self):
        folder = self.make_batch("batch", [
            ("gone", "done", [IMAGE]),
            ("file", "done", [IMAGE]),
            ("record", "done", [IMAGE, IMAGE]),
            ("state", "done", [IMAGE]),
        ])
        batch = Batch(folder)
        picked = {self.choose(folder, task) for task in ("gone", "file", "record", "state")}
        plan = batch.load()
        plan["requests"] = [task for task in plan["requests"] if task["id"] != "gone"]
        write_json(batch.snapshot, {"plan": plan, "confirmation": sha(canonical(plan))})
        (folder / "images/file/001.png").write_bytes(IMAGE + b"changed")
        state = batch.get({"id": "record"})
        state["outputs"][0]["sha256"] = "0" * 64
        batch.set({"id": "record"}, "done", outputs=state["outputs"])
        (folder / "requests/state.json").unlink()
        report = self.exact([folder], picked)
        self.assertEqual(report["selected_requests"], 4)
        self.assertEqual({row["id"]: row["reason"] for row in report["skipped_images"]},
                         {"gone": "selection_task_missing", "file": "hash_mismatch",
                          "record": "selection_record_changed", "state": "selection_state_unavailable"})
        self.assertEqual(report["copied_images"], 0)
        self.assertFalse(self.out.exists())

    def test_exact_still_copies_current_selection_after_other_batch_disappears(self):
        a = self.make_batch("a", [("x", "done", [IMAGE + b"a"])])
        b = self.make_batch("b", [("x", "done", [IMAGE + b"b"])])
        picked = {self.choose(a, "x"), self.choose(b, "x")}
        b.rename(self.root / "moved")
        report = self.exact([a, b], picked)
        self.assertEqual(report["selected_requests"], 2)
        self.assertEqual(report["copied_images"], 1)
        self.assertEqual(report["skipped_images"][0]["reason"], "selection_batch_unavailable")
        self.assertEqual((self.out / "x__001.png").read_bytes(), IMAGE + b"a")

    def test_exact_reports_corrupt_batch_and_status_records_and_keeps_other_images(self):
        valid = self.make_batch("valid", [("x", "done", [IMAGE + b"valid"])])
        invalid = self.make_batch("invalid", [
            ("empty-object", "done", [IMAGE]),
            ("invalid-type", "done", [IMAGE]),
            ("nested", "done", [IMAGE]),
        ])
        nested_batch = self.make_batch("nested-batch", [("x", "done", [IMAGE])])
        picked = {self.choose(valid, "x"), self.choose(nested_batch, "x")}
        picked.update(self.choose(invalid, name) for name in ("empty-object", "invalid-type", "nested"))
        nested = "[" * 5000 + "null" + "]" * 5000
        (invalid / "requests/empty-object.json").write_text("[]", encoding="utf-8")
        (invalid / "requests/invalid-type.json").write_text(
            json.dumps({"id": "invalid-type", "state": []}), encoding="utf-8"
        )
        (invalid / "requests/nested.json").write_text(nested, encoding="utf-8")
        (nested_batch / "snapshot.json").write_text(nested, encoding="utf-8")
        report = self.exact([valid, invalid, nested_batch], picked)
        self.assertEqual(report["selected_requests"], 5)
        self.assertEqual(report["copied_images"], 1)
        self.assertEqual({(Path(row["batch"]), row["id"]): row["reason"]
                          for row in report["skipped_images"]}, {
            (invalid, "empty-object"): "selection_state_unavailable",
            (invalid, "invalid-type"): "selection_state_unavailable",
            (invalid, "nested"): "selection_state_unavailable",
            (nested_batch, "x"): "selection_batch_unavailable",
        })
        self.assertEqual((self.out / "x__001.png").read_bytes(), IMAGE + b"valid")
        self.assertTrue((self.out / "export.json").is_file())

    def test_empty_exact_selection_cannot_fall_back_to_all(self):
        folder = self.make_batch("batch", [("x", "done", [IMAGE])])
        with self.assertRaisesRegex(ValueError, "至少选择一张图片"):
            self.exact([folder], set())
        self.assertFalse(self.out.exists())

    def test_exact_aborts_if_selection_refers_to_an_unsupplied_batch(self):
        a = self.make_batch("a", [("x", "done", [IMAGE])])
        b = self.make_batch("b", [("x", "done", [IMAGE])])
        with self.assertRaisesRegex(ValueError, "未指定的批次"):
            self.exact([a], {self.choose(a, "x"), self.choose(b, "x")})
        self.assertFalse(self.out.exists())


    def test_help_needs_no_gateway(self):
        self.assertIn("export", self.cli("help"))
        self.assertIn("Batch Image", self.cli("help"))
