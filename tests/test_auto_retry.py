import base64
import io
from itertools import count
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))

from batch_image.capabilities import Catalog, supports_operation
from batch_image.provider import Response
from batch_image.submission import WorkbenchRun, _task, execute_run, preview_run, run_status
from batch_image.uncertain_review import execute_uncertain_retry, preview_uncertain_retry, review_uncertain
from batch_image.workbench import create_candidate_snapshot, create_run_snapshot, load_candidate_snapshot, load_run_snapshot


class GatewayFixture:
    ports = count(18123)
    api_key = "fixture-key"

    def __init__(self):
        self.endpoint = f"http://127.0.0.1:{next(self.ports)}/v1"
        self.capabilities = None

    def discover(self):
        model = {"id": "model"}
        if self.capabilities is not None:
            model["capabilities"] = self.capabilities
        return Catalog({"model": model})


class AutoRetryTest(unittest.TestCase):
    def setUp(self):
        self.gateway = GatewayFixture()
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        gallery = root / "gallery"
        gallery.mkdir()
        image = io.BytesIO()
        Image.new("RGB", (3, 3), "blue").save(image, "PNG")
        self.png = image.getvalue()
        self.ids = ["safe", "done", "unknown", "parameter", "auth", "save", "service", "generic", "local"]
        for name in self.ids:
            (gallery / f"{name}.png").write_bytes(self.png)
        self.batch = root / "batch"
        create_candidate_snapshot(
            gallery, [{"id": name, "path": f"{name}.png", "prompt": name} for name in self.ids],
            {"prompt": "测试"}, self.batch,
        )

    def prepare(self, ids):
        return preview_run(self.batch, ids, self.gateway.endpoint, self.gateway.discover(), "model", "default", 1)

    def respond(self, result="success", retry_after="0"):
        if result == "success":
            body = json.dumps({"data": [{"b64_json": base64.b64encode(self.png).decode()}]}).encode()
            return Response(200, body, None, None)
        if result == "limited":
            return Response(429, b'{"error":{"code":"rate_limit_exceeded"}}', None, retry_after)
        if result == "generic":
            return Response(429, b'{"error":{"code":"image_generation_error"}}', None, retry_after)
        return Response(503, b"{}", None, None)

    def main_run(self, ids, send):
        with patch("batch_image.provider.send", return_value=send):
            return execute_run(self.batch, self.prepare(ids), self.gateway)

    def change_status(self, run, name, state, **details):
        task = next(task for task in run.load()["requests"] if task["id"] == name)
        run.set(task, state, **details)

    def auto(self, run_id, **kwargs):
        # Test the public API without preventing tests for prepared/detected runs from loading.
        try:
            from batch_image.auto_retry import execute_auto_retry
        except ModuleNotFoundError:
            self.fail("自动重跑入口尚未实现")
        return execute_auto_retry(self.batch, run_id, self.gateway, **kwargs)

    def test_auto_dispatches_only_explicitly_rejected_by_rate_limit(self):
        original = create_run_snapshot(self.batch, self.ids, "model", "default",
                                       {"endpoint": self.gateway.endpoint, "user_limit": 1, "gateway_limit": None})
        run = WorkbenchRun(self.batch, original["run_id"])
        candidate = load_candidate_snapshot(self.batch)
        run.init({"batch_dir": str(run.folder), "endpoint": self.gateway.endpoint, "concurrency": 1,
                  "requests": [_task(candidate, item, "model", "default") for item in candidate["selected"]]})
        self.change_status(run, "safe", "uncertain", http_status=429, reason="rate_limited", rate_limit_explicit=True)
        self.change_status(run, "done", "done")
        self.change_status(run, "unknown", "uncertain", reason="no_confirmed_response")
        self.change_status(run, "parameter", "failed", http_status=400, reason="parameter_rejected")
        self.change_status(run, "auth", "failed", http_status=401, reason="request_rejected")
        self.change_status(run, "save", "uncertain", http_status=200, reason="output_io_error")
        self.change_status(run, "service", "uncertain", http_status=503, reason="unexpected_http_status")
        self.change_status(run, "generic", "uncertain", http_status=429, reason="rate_limited")
        self.change_status(run, "local", "uncertain", http_status=429, reason="rate_limited", rate_limit_explicit=True)
        local_task = next(task for task in run.load()["requests"] if task["id"] == "local")
        folder, owned = run.output_folder(local_task)
        run.save_output(local_task, folder / "001.png", self.png, owned_dirs=owned)
        with patch("batch_image.provider.send", return_value=self.respond()) as sent:
            result = self.auto(run.run_id)
            repeated = self.auto(run.run_id)
        self.assertEqual(sent.call_count, 1)
        self.assertEqual(result["rounds"], 1)
        self.assertEqual(repeated["run_ids"], [])
        self.assertEqual(result["status"]["counts"], {"done": 1})
        child = load_run_snapshot(self.batch, result["run_ids"][0])
        self.assertEqual(child["retry_of"], run.run_id)
        self.assertEqual(child["selected_ids"], ["safe"])
        remaining = review_uncertain(self.batch, run.run_id)
        self.assertEqual({row["id"] for row in remaining["rows"]},
                         {"unknown", "parameter", "auth", "save", "service", "generic", "local"})
        self.assertTrue(next(row for row in remaining["rows"] if row["id"] == "unknown")["manual_retryable"])
        self.assertFalse(any(row["retryable"] for row in remaining["rows"]))

    def test_every_round_preserves_parent_and_default_maximum_is_three(self):
        original = self.main_run(["safe"], self.respond("limited"))
        with patch("batch_image.provider.send", return_value=self.respond("limited")) as sent:
            result = self.auto(original["run_id"])
            adjusted = self.auto(result["run_ids"][-1], max_rounds=1)
        self.assertEqual(sent.call_count, 4)
        self.assertEqual(result["rounds"], 3)
        self.assertEqual(adjusted["rounds"], 1)
        parents = [original["run_id"], *result["run_ids"]]
        for child, parent in zip([*result["run_ids"], *adjusted["run_ids"]], parents):
            self.assertEqual(load_run_snapshot(self.batch, child)["retry_of"], parent)

    def test_local_check_recovers_interrupted_completion_without_network(self):
        original = self.main_run(["local"], self.respond())
        run = WorkbenchRun(self.batch, original["run_id"])
        self.change_status(run, "local", "sending")
        with patch("batch_image.provider.send") as sent:
            result = self.auto(run.run_id)
        sent.assert_not_called()
        self.assertEqual(result["run_ids"], [])
        self.assertEqual(result["status"]["counts"], {"done": 1})

    def test_rate_limit_after_last_task_is_retained_and_wait_can_be_cancelled(self):
        original = self.main_run(["safe"], self.respond("limited", "30"))
        self.assertGreater(original["scheduler"]["not_before"], time.time())
        cancel = Event()
        events = []

        def on_event(event):
            events.append(event)
            if event["type"] == "auto_retry_cooldown":
                cancel.set()

        with patch("batch_image.provider.send") as sent:
            result = self.auto(original["run_id"], stop_event=cancel, on_event=on_event)
        sent.assert_not_called()
        self.assertEqual(result["run_ids"], [])
        self.assertTrue(result["stopped"])
        self.assertEqual([event["type"] for event in events if "cooldown" in event["type"]], ["auto_retry_cooldown"])

    def test_stopped_run_does_not_launch_another_round(self):
        original = self.main_run(["safe"], self.respond("limited"))
        cancel = Event()

        def on_event(event):
            if event["type"] == "rate_limited":
                cancel.set()

        with patch("batch_image.provider.send", return_value=self.respond("limited")) as sent:
            result = self.auto(original["run_id"], stop_event=cancel, on_event=on_event)
        self.assertEqual(sent.call_count, 1)
        self.assertTrue(result["stopped"])
        self.assertEqual(result["rounds"], 1)

    def test_timeout_in_retry_run_never_causes_next_round(self):
        original = self.main_run(["safe"], self.respond("limited"))
        with patch("batch_image.provider.send", side_effect=TimeoutError("response timeout")) as sent:
            result = self.auto(original["run_id"])
        self.assertEqual(sent.call_count, 1)
        self.assertEqual(result["rounds"], 1)
        status = result["status"]["requests"][0]
        self.assertEqual(status["state"], "uncertain")
        self.assertEqual(status["reason"], "no_confirmed_response")

    def test_launch_rechecks_rejection_after_preview(self):
        original = self.main_run(["safe"], self.respond("limited"))
        run = WorkbenchRun(self.batch, original["run_id"])
        preview = preview_uncertain_retry(self.batch, run.run_id, ["safe"], self.gateway, auto_retry=True)
        self.change_status(run, "safe", "uncertain", reason="no_confirmed_response")
        with patch("batch_image.provider.send") as sent:
            with self.assertRaisesRegex(ValueError, "不再符合自动重跑条件"):
                execute_uncertain_retry(self.batch, preview, self.gateway, auto_retry=True)
        sent.assert_not_called()
        self.assertEqual(len(list((self.batch / "runs").iterdir())), 1)

    def test_gateway_cooldown_applies_across_same_batch_runs(self):
        original = self.main_run(["safe"], self.respond("limited"))
        other = self.main_run(["generic"], self.respond("generic", "30"))
        cancel = Event()

        def on_event(event):
            if event["type"] == "auto_retry_cooldown":
                cancel.set()

        with patch("batch_image.provider.send") as sent:
            result = self.auto(original["run_id"], stop_event=cancel, on_event=on_event)
        sent.assert_not_called()
        self.assertTrue(result["stopped"])
        self.assertGreater(run_status(self.batch, other["run_id"])["resume_after_seconds"], 0)

    def test_gateway_cooldown_applies_across_batches_in_same_process(self):
        original = self.main_run(["safe"], self.respond("limited"))
        first_batch = self.batch
        self.batch = first_batch.with_name("other-batch")
        create_candidate_snapshot(
            first_batch.parent / "gallery", [{"id": "other", "path": "generic.png"}],
            {"prompt": "另一个批次"}, self.batch,
        )
        self.main_run(["other"], self.respond("generic", "30"))
        self.batch = first_batch
        cancel = Event()

        def on_event(event):
            if event["type"] == "auto_retry_cooldown":
                cancel.set()

        with patch("batch_image.provider.send", return_value=self.respond()) as sent:
            result = self.auto(original["run_id"], stop_event=cancel, on_event=on_event)
        sent.assert_not_called()
        self.assertTrue(result["stopped"])

    def test_review_does_not_report_pending_or_done_as_unresolved(self):
        original = self.main_run(["safe", "done", "auth", "parameter"], self.respond())
        run = WorkbenchRun(self.batch, original["run_id"])
        self.change_status(run, "safe", "pending")
        self.change_status(run, "auth", "failed", http_status=403, reason="request_rejected")
        self.change_status(run, "parameter", "blocked", reason="input_unavailable_or_changed")
        report = review_uncertain(self.batch, run.run_id)
        self.assertEqual({row["id"]: row["retryable"] for row in report["rows"]},
                         {"auth": False, "parameter": False})

    def test_text_preview_honors_operation_capabilities_for_fixed_counts(self):
        self.batch = self.batch.with_name("text-only")
        create_candidate_snapshot(None, [{"id": "text", "group_kind": "text"}],
                                  {"name": "文生图", "prompt": "测试"}, self.batch)
        self.gateway.capabilities = {"n": [1], "generate": {"n": [2]}}
        incompatible = self.prepare(["text"])
        self.assertEqual(incompatible["expected_images"], 1)
        self.assertIn(("n", "text"), [(row["field"], row["group_id"]) for row in incompatible["conflicts"]])
        self.gateway.capabilities = {"n": [2], "generate": {"n": [1]}}
        self.assertFalse(self.prepare(["text"])["conflicts"])
        self.gateway.capabilities = {"generate": {"operations": ["edit"]}}
        self.assertFalse(supports_operation(self.gateway.discover(), "model", "generate"))
        self.assertIn("operation", [row["field"] for row in self.prepare(["text"])["conflicts"]])

    def test_retry_with_frozen_wire_blocks_newly_incompatible_operation_settings(self):
        original = self.main_run(["safe"], self.respond("limited"))
        self.gateway.capabilities = {"n": [1], "edit": {"n": [2]}}
        run_id = original["run_id"]
        preview = preview_uncertain_retry(self.batch, run_id, ["safe"], self.gateway, auto_retry=True)
        self.assertIn("n", [row["field"] for row in preview["conflicts"]])
        with patch("batch_image.provider.send") as sent:
            with self.assertRaisesRegex(ValueError, "冲突"):
                self.auto(run_id)
        sent.assert_not_called()
