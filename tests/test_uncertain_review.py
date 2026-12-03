import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))

from batch_image.capabilities import Catalog
from batch_image.manifest import sha
from batch_image.provider import Response
from batch_image.submission import WorkbenchRun, _task
from batch_image.uncertain_review import execute_uncertain_retry, preview_uncertain_retry, review_uncertain
from batch_image.workbench import create_candidate_snapshot, create_run_snapshot, load_run_snapshot


class TestGateway:
    endpoint = "http://127.0.0.1:18123/v1"
    api_key = "fixture-key"

    def __init__(self):
        self.catalog = Catalog({"model": {"id": "model"}})
        self.reads = 0

    def discover(self):
        self.reads += 1
        return self.catalog


def image_bytes(format="PNG"):
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "blue").save(buffer, format)
    return buffer.getvalue()


class UncertainReviewTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        source = self.root / "gallery"
        source.mkdir()
        self.source = source
        self.batch_dir = self.root / "batch"
        self.gateway = TestGateway()
        for task_id in ("one", "two", "other"):
            (source / f"{task_id}.png").write_bytes(image_bytes())
        self.candidate = create_candidate_snapshot(
            source, [{"id": name, "path": f"{name}.png", "params": {"n": n}}
                     for name, n in (("one", 1), ("two", 2), ("other", 1))],
            {"prompt": "测试"}, self.batch_dir,
        )
        run = create_run_snapshot(
            self.batch_dir, ["one", "two", "other"], "model", "default",
            {"endpoint": self.gateway.endpoint, "user_limit": 2, "gateway_limit": None},
        )
        self.run = WorkbenchRun(self.batch_dir, run["run_id"])
        self.tasks = {row["id"]: _task(self.candidate, row, "model", "default")
                      for row in self.candidate["selected"]}
        self.run.init({"batch_dir": str(self.run.folder), "endpoint": self.gateway.endpoint,
                       "concurrency": 2, "requests": list(self.tasks.values())})

    def state(self, task_id, state="uncertain", **details):
        self.run.set(self.tasks[task_id], state, **details)

    def saved(self, task_id, blobs, *, record=True):
        task = self.tasks[task_id]
        folder, owned = self.run.output_folder(task)
        rows = []
        for index, data in enumerate(blobs, 1):
            path = folder / f"{index:03}.png"
            if record:
                self.run.save_output(task, path, data, owned_dirs=owned)
            else:
                path.write_bytes(data)
            rows.append({"path": path.relative_to(self.run.folder).as_posix(), "sha256": sha(data)})
        return rows

    def completed_evidence(self, task_id, count=1):
        records = [
            {"event": "dispatched", "task_id": task_id, "attempt": task_id, "session": "test"},
            {"event": "result", "state": "done", "expected_images": count, "saved_images": count,
             "attempt": task_id, "session": "test"},
        ]
        with (self.run.folder / "timing-events.jsonl").open("a", encoding="utf-8") as stream:
            for row in records:
                stream.write(json.dumps(row) + "\n")

    def test_complete_registered_output_recovers_interrupted_state_without_inventing_http(self):
        outputs = self.saved("one", [image_bytes()])
        self.state("one", "sending")
        self.completed_evidence("one")
        partial = self.saved("two", [image_bytes()])
        self.state("two", reason="output_count_or_format_mismatch",
                   outputs=partial, http_status=200)
        report = review_uncertain(self.batch_dir, self.run.run_id)
        self.assertEqual(report["promoted"], 1)
        self.assertEqual(report["remaining"], 1)
        self.assertEqual([row["id"] for row in report["rows"]], ["one", "two"])
        one, two = (self.run.get(self.tasks[name]) for name in ("one", "two"))
        self.assertEqual(one["state"], "done")
        self.assertEqual(one["outputs"], outputs)
        self.assertNotIn("http_status", one)
        self.assertEqual(one["local_review"]["previous_state"], "sending")
        self.assertEqual(two["state"], "uncertain")
        self.assertEqual(two["outputs"], partial)
        self.assertEqual(report["rows"][1]["valid_images"], 1)
        self.assertEqual(report["rows"][1]["review_reason"], "incomplete_output")

    def test_interrupted_before_response_completion_preserves_valid_images_but_stays_uncertain(self):
        self.saved("one", [image_bytes()])
        self.state("one", "sending")
        report = review_uncertain(self.batch_dir, self.run.run_id)
        self.assertEqual(report["promoted"], 0)
        self.assertEqual(report["rows"][0]["valid_images"], 1)
        self.assertEqual(report["rows"][0]["review_reason"], "completion_unverified")
        self.assertEqual(self.run.get(self.tasks["one"])["state"], "sending")

    def test_rejects_tampered_or_wrong_image_and_leaves_original_state(self):
        fixtures = [
            ("one", [image_bytes()], True, "output_identity_mismatch"),
            ("two", [image_bytes("JPEG"), image_bytes()], True, "invalid_output_image"),
            ("other", [image_bytes()], False, "unregistered_output"),
        ]
        prior = {}
        for name, blobs, register, _ in fixtures:
            outputs = self.saved(name, blobs, record=register)
            self.state(name, reason="no_confirmed_response", outputs=outputs)
            prior[name] = self.run.get(self.tasks[name])
        (self.run.images / "one" / "001.png").write_bytes(b"modified")
        report = review_uncertain(self.batch_dir, self.run.run_id)
        self.assertEqual(report["promoted"], 0)
        self.assertEqual({row["id"]: row["review_reason"] for row in report["rows"]},
                         {name: reason for name, _, _, reason in fixtures})
        self.assertEqual({name: self.run.get(self.tasks[name]) for name in prior}, prior)

    def test_complete_output_requires_original_source_and_consistent_count(self):
        output = self.saved("one", [image_bytes()])
        self.state("one", reason="lost_status", outputs=output, expected_images=1, saved_images=1)
        (self.source / "one.png").write_bytes(b"changed")
        self.state("two", reason="output_count_or_format_mismatch",
                   outputs=self.saved("two", [image_bytes(), image_bytes()]), invalid_output_indices=[3])
        report = review_uncertain(self.batch_dir, self.run.run_id)
        self.assertEqual(report["promoted"], 0)
        self.assertEqual({row["id"]: row["review_reason"] for row in report["rows"]}, {
            "one": "source_unverified", "two": "output_count_conflict",
        })
        self.assertEqual(report["rows"][1]["valid_images"], 2)

    def test_manual_retry_is_new_linked_run_and_old_preview_cannot_resend(self):
        self.state("one", reason="no_confirmed_response")
        self.state("two", reason="no_confirmed_response")
        first = preview_uncertain_retry(self.batch_dir, self.run.run_id, ["one"], self.gateway)
        self.assertEqual(first["source_run_id"], self.run.run_id)
        self.assertEqual(first["selected_ids"], ["one"])
        prior = self.run.get(self.tasks["one"])
        with patch("batch_image.provider.send", return_value=Response(400, b"{}", None, None)) as sent:
            result = execute_uncertain_retry(self.batch_dir, first, self.gateway)
            with self.assertRaisesRegex(ValueError, "已经创建重跑"):
                execute_uncertain_retry(self.batch_dir, first, self.gateway)
        self.assertEqual(sent.call_count, 1)
        child = load_run_snapshot(self.batch_dir, result["run_id"])
        self.assertNotEqual(child["run_id"], self.run.run_id)
        self.assertEqual(child["scheduler"]["source_run_id"], self.run.run_id)
        self.assertEqual(child["selected_ids"], ["one"])
        self.assertEqual(self.run.get(self.tasks["one"]), prior)
        with self.assertRaisesRegex(ValueError, "已经创建重跑"):
            preview_uncertain_retry(self.batch_dir, self.run.run_id, ["two", "one"], self.gateway)
        other = preview_uncertain_retry(self.batch_dir, self.run.run_id, ["two"], self.gateway)
        self.assertEqual(other["expected_images"], 2)

    def test_manual_retry_refuses_nonselected_changed_or_locally_recoverable_items(self):
        self.state("one", reason="no_confirmed_response")
        with self.assertRaisesRegex(ValueError, "明确选择"):
            preview_uncertain_retry(self.batch_dir, self.run.run_id, [], self.gateway)
        with self.assertRaisesRegex(ValueError, "待核查"):
            preview_uncertain_retry(self.batch_dir, self.run.run_id, ["two"], self.gateway)
        first = preview_uncertain_retry(self.batch_dir, self.run.run_id, ["one"], self.gateway)
        saved = self.saved("one", [image_bytes()])
        self.state("one", outputs=saved, expected_images=1, saved_images=1)
        with patch("batch_image.provider.send") as sent:
            with self.assertRaisesRegex(ValueError, "已在本地保存完整"):
                execute_uncertain_retry(self.batch_dir, first, self.gateway)
            sent.assert_not_called()
        (self.source / "one.png").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "原图已变更"):
            preview_uncertain_retry(self.batch_dir, self.run.run_id, ["one"], self.gateway)
        self.assertEqual(self.gateway.reads, 1)

    def test_manual_retry_uses_confirmed_submission_overrides(self):
        from batch_image.submission import execute_run, preview_run

        batch_dir = self.root / "fresh-batch"
        create_candidate_snapshot(self.source, [{"id": "two", "path": "two.png", "params": {"n": 2}}],
                                  {"prompt": "测试"}, batch_dir)
        settings = {"size": "1536x1024", "quality": "high", "n": 1}
        preview = preview_run(batch_dir, ["two"], self.gateway.endpoint, self.gateway.catalog,
                              "model", "default", 2, run_params=settings)
        with patch("batch_image.provider.send", return_value=Response(200, b"{}", None, None)) as sent:
            result = execute_run(batch_dir, preview, self.gateway)
            retry = preview_uncertain_retry(batch_dir, result["run_id"], ["two"], self.gateway)
            self.assertEqual(retry["expected_images"], 1)
            child = execute_uncertain_retry(batch_dir, retry, self.gateway)
        self.assertEqual(sent.call_count, 2)
        for call in sent.call_args_list:
            body = call.args[2][1]
            self.assertIn(b'name="size"\r\n\r\n1536x1024\r\n', body)
            self.assertIn(b'name="n"\r\n\r\n1\r\n', body)
        self.assertEqual(load_run_snapshot(batch_dir, child["run_id"])["run_params"], settings)

    def test_manual_retry_rechecks_gateway_and_cancellation_makes_no_child(self):
        self.state("one", reason="no_confirmed_response")
        first = preview_uncertain_retry(self.batch_dir, self.run.run_id, ["one"], self.gateway)
        stop = Event()
        stop.set()
        with patch("batch_image.provider.send") as sent:
            self.assertIsNone(execute_uncertain_retry(self.batch_dir, first, self.gateway, stop_event=stop)["run_id"])
            self.gateway.catalog = Catalog({})
            with self.assertRaisesRegex(ValueError, "已变更"):
                execute_uncertain_retry(self.batch_dir, first, self.gateway)
            sent.assert_not_called()
        self.assertEqual(len(list((self.batch_dir / "runs").iterdir())), 1)

    def test_uninitialized_child_cannot_send_and_does_not_block_a_new_confirmation(self):
        self.state("one", reason="no_confirmed_response")
        create_run_snapshot(self.batch_dir, ["one"], "model", "default",
                            {"endpoint": self.gateway.endpoint, "user_limit": 2, "gateway_limit": None,
                             "source_run_id": self.run.run_id})
        preview = preview_uncertain_retry(self.batch_dir, self.run.run_id, ["one"], self.gateway)
        self.assertEqual(preview["selected_ids"], ["one"])

    def test_unreadable_initialized_history_refuses_duplicate_retry(self):
        self.state("one", reason="no_confirmed_response")
        preview = preview_uncertain_retry(self.batch_dir, self.run.run_id, ["one"], self.gateway)
        with patch("batch_image.provider.send", return_value=Response(400, b"{}", None, None)) as sent:
            result = execute_uncertain_retry(self.batch_dir, preview, self.gateway)
            child = self.batch_dir / "runs" / result["run_id"]
            (child / "run.json").write_text("bad history", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "无法核对.*运行历史"):
                execute_uncertain_retry(self.batch_dir, preview, self.gateway)
        self.assertEqual(sent.call_count, 1)


if __name__ == "__main__":
    unittest.main()
