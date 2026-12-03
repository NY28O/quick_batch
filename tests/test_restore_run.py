from pathlib import Path
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from PIL import Image

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"
sys.path.insert(0, str(SCRIPTS))

from batch_image.manifest import canonical, read_json, sha
from batch_image.restore_run import compare_run, list_run_images, restore_run
from batch_image.runner import write_json
from batch_image.workbench import create_candidate_snapshot, create_run_snapshot, record_artifact


class RestoreRunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.library, self.batch = root / "source", root / "batches" / "demo"
        self.library.mkdir()
        for task in ("one", "two", "three"):
            self._png(self.library / (task + ".png"), "#1188ff", (3, 3, 13, 13))
        create_candidate_snapshot(self.library, [{"id": name, "path": name + ".png"}
                                  for name in ("one", "two", "three")],
                                  {"prompt": "编辑原图"}, self.batch)
        self.run_id = create_run_snapshot(self.batch, ["one", "two", "three"], "example",
                                          "transparent", {})["run_id"]
        self.run = self.batch / "runs" / self.run_id
        (self.run / "requests").mkdir()

    @staticmethod
    def _png(path, color, box):
        original = Image.new("RGBA", (16, 16))
        original.paste(color, box)
        original.save(path)

    def _raws(self, task, *colors, mismatch=False):
        directory = self.run / "raw" / task
        directory.mkdir(parents=True)
        records, outputs = [], []
        for index, color in enumerate(colors, 1):
            path = directory / f"{index:03}.png"
            self._png(path, color, (2, 4, 12, 14))
            digest = sha(path.read_bytes())
            records.append(record_artifact(self.batch, "raw", path,
                                           {"run_id": self.run_id, "task_id": task, "index": index}))
            outputs.append({"path": path.relative_to(self.run).as_posix(),
                            "sha256": sha(b"wrong") if mismatch else digest})
        write_json(self.run / "requests" / f"{task}.json",
                   {"id": task, "state": "done", "outputs": outputs})
        return records

    def test_restores_each_output_including_sibling_outputs_and_lists_missing_task(self):
        outputs = self._raws("one", "#f00", "#0f0") + self._raws("two", "#00f")
        self.assertEqual([row["id"] for row in list_run_images(self.batch, self.run_id)
                          if row["selected"]], [row["id"] for row in outputs])

        restored = restore_run(self.batch, self.run_id)

        self.assertEqual(len(restored), 3)
        self.assertEqual({row["status"] for row in restored}, {"passed"})
        self.assertEqual({row["id"] for row in restored}, {row["id"] for row in outputs})
        for row in restored:
            self.assertEqual(row["diagnostics"]["iou"], 1.0)
            self.assertTrue(Path(row["restored_path"]).is_file())
        missing = list_run_images(self.batch, self.run_id)[-1]
        self.assertEqual(missing["task_id"], "three")
        self.assertEqual(missing["status"], "missing")
        self.assertFalse(missing["selected"])
        self.assertEqual(len(read_json(self.run / "restore-report.json")["rows"]), 3)
        self.assertFalse((self.run / "compare").exists())

    def test_mismatched_pairing_and_source_hash_are_reported_without_creating_restore_directory(self):
        self._raws("one", "#f00", mismatch=True)
        self._raws("two", "#0f0")
        self._png(self.library / "two.png", "#aaa", (3, 3, 13, 13))

        rows = {row["task_id"]: row for row in restore_run(self.batch, self.run_id)}

        self.assertIn("记录", " ".join(rows["one"]["diagnostics"]["issues"]))
        self.assertIn("原图", " ".join(rows["two"]["diagnostics"]["issues"]))
        self.assertFalse((self.run / "restore").exists())
        self.assertFalse((self.run / "compare").exists())

    def test_detects_all_runs_once_and_never_generates_recovery_artifacts(self):
        first, = self._raws("one", "#f00")
        first_run = self.run
        self.run_id = create_run_snapshot(self.batch, ["two"], "example", "transparent", {})["run_id"]
        self.run = self.batch / "runs" / self.run_id
        (self.run / "requests").mkdir()
        second, = self._raws("two", "#0f0")
        from batch_image.restore_run import detect_batch, detect_image

        with patch("batch_image.restore._png_bytes", side_effect=AssertionError("检测不能编码恢复稿")), \
                patch("batch_image.restore_run.detect_image", wraps=detect_image) as inspect:
            result = detect_batch(self.batch)
            repeated = detect_batch(self.batch)

        rows = result["rows"]
        checked = {row["id"]: row for row in rows}
        self.assertEqual(set(checked), {first["id"], second["id"]})
        self.assertEqual({row["detection_status"] for row in checked.values()}, {"passed"})
        self.assertEqual({row["run_id"] for row in checked.values()}, {first_run.name, self.run_id})
        self.assertEqual(inspect.call_count, 2)
        self.assertEqual(repeated["rows"], rows)
        self.assertEqual(result["reused"], 0)
        self.assertEqual(repeated["reused"], 2)
        self.assertEqual(len(read_json(self.batch / "detection-report.json")["rows"]), len(rows))
        for run in (first_run, self.run):
            self.assertFalse((run / "restore").exists())
            self.assertFalse((run / "compare").exists())
            self.assertFalse((run / "restore-report.json").exists())
            self.assertEqual(list_run_images(self.batch, run.name)[0]["detection_status"], "passed")
        self.assertEqual({row["kind"] for row in read_json(self.batch / "resources.json")}, {"raw"})

    def test_detection_updates_changed_input_and_keeps_the_restoration_result_separate(self):
        raw, = self._raws("one", "#f00")
        from batch_image.restore_run import detect_batch

        first, = restore_run(self.batch, self.run_id, [raw["id"]])
        initially = detect_batch(self.batch)["rows"][0]
        self.assertEqual(initially["detection_status"], "passed")
        self.assertEqual(initially["restored_path"], first["restored_path"])

        self._png(self.library / "one.png", "#aaa", (3, 3, 13, 13))
        changed = detect_batch(self.batch)["rows"][0]

        self.assertEqual(changed["detection_status"], "anomaly")
        self.assertIn("原图", " ".join(changed["detection_diagnostics"]["issues"]))
        self.assertEqual(changed["status"], "passed")
        self.assertEqual(changed["restored_path"], first["restored_path"])
        self.assertEqual(len(read_json(self.batch / "detection-report.json")["rows"]), 1)

    def test_listing_retires_stale_pass_and_keeps_detected_anomaly(self):
        self._raws("one", "#f00")
        from batch_image.restore_run import detect_batch

        self.assertEqual(detect_batch(self.batch)["rows"][0]["detection_status"], "passed")
        path = self.run / "raw" / "one" / "001.png"
        original = path.read_bytes()
        path.write_bytes(b"changed image")

        row = list_run_images(self.batch, self.run_id)[0]
        self.assertEqual(row["detection_status"], "pending")
        self.assertIsNone(row["detection_diagnostics"])
        self.assertTrue(row["selected"])

        changed = detect_batch(self.batch)["rows"][0]
        row = list_run_images(self.batch, self.run_id)[0]
        self.assertEqual(row["detection_status"], "anomaly")
        self.assertIn("校验值", " ".join(row["detection_diagnostics"]["issues"]))
        self.assertEqual(row["detection_diagnostics"], changed["detection_diagnostics"])

        path.write_bytes(original)
        self.assertEqual(detect_batch(self.batch)["rows"][0]["detection_status"], "passed")
        self.assertEqual(list_run_images(self.batch, self.run_id)[0]["detection_status"], "passed")

    def test_cancelling_detection_creates_no_report(self):
        self._raws("one", "#f00")
        from batch_image.restore_run import detect_batch

        stopped = Event()
        stopped.set()

        self.assertEqual(detect_batch(self.batch, stopped)["rows"], [])
        self.assertFalse((self.batch / "detection-report.json").exists())

    def test_one_invalid_run_snapshot_does_not_stop_detection_of_other_runs(self):
        bad, = self._raws("one", "#f00")
        bad_run = self.run
        self.run_id = create_run_snapshot(self.batch, ["two"], "example", "transparent", {})["run_id"]
        self.run = self.batch / "runs" / self.run_id
        (self.run / "requests").mkdir()
        good, = self._raws("two", "#0f0")
        from batch_image.restore_run import detect_batch

        detect_batch(self.batch)
        broken = bad_run / "run.json"
        broken.write_bytes(b"broken snapshot")
        detected = detect_batch(self.batch)

        self.assertEqual([row["id"] for row in detected["rows"]], [good["id"]])
        self.assertEqual(detected["rows"][0]["detection_status"], "passed")
        self.assertEqual(len(detected["errors"]), 1)
        self.assertIn(bad_run.name, detected["errors"][0])
        self.assertEqual(broken.read_bytes(), b"broken snapshot")
        self.assertEqual({row["id"] for row in read_json(self.batch / "detection-report.json")["rows"]},
                         {good["id"], bad["id"]})

    def test_corrupt_restore_report_does_not_prevent_detection_of_its_run(self):
        raw, = self._raws("one", "#f00")
        report_path = self.run / "restore-report.json"
        report_path.write_bytes(b"broken report")
        from batch_image.restore_run import detect_batch

        result = detect_batch(self.batch)

        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["rows"][0]["id"], raw["id"])
        self.assertEqual(result["rows"][0]["detection_status"], "passed")
        self.assertEqual(list_run_images(self.batch, self.run_id)[0]["detection_status"], "passed")
        self.assertEqual(report_path.read_bytes(), b"broken report")

    def test_generates_comparison_only_for_explicit_rows_including_missing_restoration(self):
        a, b = self._raws("one", "#f00", "#0f0")
        c, = self._raws("two", "#00f")
        restore_run(self.batch, self.run_id, [a["id"]])

        compared = compare_run(self.batch, self.run_id, [a["id"], b["id"]], dark=True)

        self.assertEqual({row["id"] for row in compared}, {a["id"], b["id"]})
        registry = read_json(self.batch / "resources.json")
        self.assertEqual({row["source"]["raw_id"] for row in registry if row["kind"] == "compare"},
                         {a["id"], b["id"]})
        self.assertNotIn(c["id"], {row["id"] for row in compared})
        for row in compared:
            with Image.open(row["comparison_path"]) as image:
                self.assertEqual(image.format, "PNG")

    def test_cancelled_restore_and_empty_comparison_do_not_create_outputs(self):
        raw, = self._raws("one", "#f00")
        stopped = Event()
        stopped.set()
        self.assertEqual(restore_run(self.batch, self.run_id, [raw["id"]], stopped), [])
        self.assertEqual(compare_run(self.batch, self.run_id, []), [])
        self.assertFalse((self.run / "restore").exists())
        self.assertFalse((self.run / "compare").exists())
        self.assertFalse((self.run / "restore-report.json").exists())

    def _retry_run(self, task, parent=None, *, legacy=False):
        previous = {"source_run_id": parent} if parent and legacy else {}
        self.run_id = create_run_snapshot(self.batch, [task], "example", "transparent", previous)["run_id"]
        self.run = self.batch / "runs" / self.run_id
        (self.run / "requests").mkdir()
        if parent and not legacy:
            run_file = self.run / "run.json"
            write_json(run_file, {**read_json(run_file), "retry_of": parent})
        return self.run_id

    def test_groups_keep_valid_siblings_and_independent_runs_without_hiding_remaining_gap(self):
        from batch_image.restore_run import list_batch_image_groups

        first_run = self.run_id
        run_file = self.run / "run.json"
        write_json(run_file, {**read_json(run_file), "wire_by_id": {"one": {"n": 3}}})
        first, missing = self._raws("one", "#f00", "#0f0")
        (self.batch / missing["relative"]).unlink()
        retry = self._retry_run("one", first_run, legacy=True)
        second, = self._raws("one", "#00f")
        independent_run = self._retry_run("one")
        independent, = self._raws("one", "#ffff00")

        groups = list_batch_image_groups(self.batch)["groups"]
        first_group = next(row for row in groups if row["chain_id"] == first_run and row["task_id"] == "one")
        independent_group = next(row for row in groups if row["chain_id"] == independent_run)
        self.assertEqual(first_group["gap"], 1)
        self.assertEqual({row["id"] for row in first_group["valid"]}, {first["id"], second["id"]})
        self.assertEqual([row["id"] for row in independent_group["valid"]], [independent["id"]])

        self._retry_run("one", retry)
        invalid, = self._raws("one", "#ffcc00")
        (self.batch / invalid["relative"]).write_bytes(b"broken image")
        groups = list_batch_image_groups(self.batch)["groups"]
        first_group = next(row for row in groups if row["chain_id"] == first_run and row["task_id"] == "one")
        self.assertEqual(first_group["gap"], 1)

        self._retry_run("one", retry)
        third, = self._raws("one", "#00ffff")
        groups = list_batch_image_groups(self.batch)["groups"]
        first_group = next(row for row in groups if row["chain_id"] == first_run and row["task_id"] == "one")
        self.assertEqual(first_group["gap"], 0)
        self.assertEqual({row["id"] for row in first_group["valid"]}, {first["id"], second["id"], third["id"]})
        self.assertEqual({row["id"] for row in first_group["history"]}, {missing["id"], invalid["id"]})

    def test_cancelling_from_progress_retains_completed_image_and_report(self):
        first, second = self._raws("one", "#f00", "#0f0")
        stop = Event()
        seen = []

        def after_image(row):
            seen.append(row["id"])
            stop.set()

        rows = restore_run(self.batch, self.run_id, [first["id"], second["id"]], stop, on_progress=after_image)

        self.assertEqual(seen, [first["id"]])
        self.assertEqual([row["id"] for row in rows], [first["id"]])
        self.assertTrue(Path(rows[0]["restored_path"]).is_file())
        self.assertEqual([row["id"] for row in read_json(self.run / "restore-report.json")["rows"]], seen)

    def test_result_without_original_is_verified_and_available_without_alignment(self):
        from batch_image.restore_run import detect_batch, list_batch_image_groups

        candidate_path = self.batch / "candidate.json"
        candidate = read_json(candidate_path)
        candidate["selected"][0].update(path=None, sha256=None, size=None, group_kind="text", name="场景方案")
        write_json(candidate_path, candidate)
        run_path = self.run / "run.json"
        write_json(run_path, {**read_json(run_path), "candidate_sha256": sha(canonical(candidate))})
        raw, = self._raws("one", "#f00")

        row = detect_batch(self.batch)["rows"][0]
        self.assertEqual(row["detection_status"], "no_alignment")
        self.assertFalse(row["needs_alignment"])
        self.assertEqual(row["source_name"], "场景方案")
        group = next(item for item in list_batch_image_groups(self.batch)["groups"] if item["task_id"] == "one")
        self.assertEqual([item["id"] for item in group["valid"]], [raw["id"]])
        self.assertEqual(group["gap"], 0)
        self.assertTrue(Path(group["valid"][0]["raw_path"]).is_file())

        refreshed, = restore_run(self.batch, self.run_id, [raw["id"]])
        self.assertEqual(refreshed["status"], "no_alignment")
        self.assertIsNone(refreshed["restored_path"])
        self.assertFalse((self.run / "restore").exists())

    def test_report_cannot_pair_a_restoration_from_another_task(self):
        first, = self._raws("one", "#f00")
        self._raws("two", "#00f")
        rows = restore_run(self.batch, self.run_id)
        report_path = self.run / "restore-report.json"
        report = read_json(report_path)
        report["rows"][0]["restored_path"] = rows[1]["restored_path"]
        write_json(report_path, report)

        row = next(item for item in list_run_images(self.batch, self.run_id) if item["id"] == first["id"])

        self.assertIsNone(row["restored_path"])
        self.assertNotEqual(row["status"], "passed")

    def test_removed_restore_can_be_recovered_again_without_overwriting_a_replacement(self):
        raw, = self._raws("one", "#f00")
        first, = restore_run(self.batch, self.run_id, [raw["id"]])
        path = Path(first["restored_path"])
        saved = path.read_bytes()
        path.unlink()
        path.write_bytes(saved)

        row = list_run_images(self.batch, self.run_id)[0]
        self.assertIsNone(row["restored_path"])
        second, = restore_run(self.batch, self.run_id, [raw["id"]])

        self.assertNotEqual(second["restored_path"], str(path))
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(Path(second["restored_path"]).read_bytes(), saved)


if __name__ == "__main__":
    unittest.main()
