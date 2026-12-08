import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))

from batch_image.capabilities import Catalog
from batch_image.auto_retry import execute_auto_retry
from batch_image.provider import Response
from batch_image import runner, submission
from batch_image.timing import read_run_timing
from batch_image.uncertain_review import execute_uncertain_retry, preview_uncertain_retry
from batch_image.workbench import create_candidate_snapshot, list_workbench_runs


RATE_LIMIT = Response(429, b'{"error":{"code":"rate_limited"}}', None, "0")


class Gateway:
    endpoint = "http://127.0.0.1:18192/v1"
    api_key = "fixture"

    def discover(self):
        return Catalog({"fixture": {"id": "fixture"}})


class RunRetryQueueTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.batch = self.root / "batch"
        self.gateway = Gateway()
        self.ids = ["first", "second", "third"]
        create_candidate_snapshot(self.source, [
            {"id": task_id, "group_kind": "text", "prompt": task_id} for task_id in self.ids
        ], {}, self.batch)

    def preview(self):
        return submission.preview_run(
            self.batch, self.ids, self.gateway.endpoint, self.gateway.discover(), "fixture", "default", 1,
        )

    def test_running_retry_joins_the_same_run_after_unsent_tasks(self):
        inbox = submission.RunRetryInbox()
        events, prompts = [], []

        def send(endpoint, api_key, prepared, timeout):
            prompts.append(json.loads(prepared[1])["prompt"])
            return RATE_LIMIT if len(prompts) == 1 else Response(400, b"{}", None, None)

        def on_event(event):
            events.append(event)
            if event["type"] == "rate_limited" and event["task"] == "first":
                inbox.enqueue(event["run_id"], ["first"])

        with patch("batch_image.provider.send", side_effect=send):
            result = submission.execute_run(
                self.batch, self.preview(), self.gateway, on_event=on_event, retry_inbox=inbox,
            )
        self.assertEqual(prompts, ["first", "second", "third", "first"])
        self.assertEqual([row["run_id"] for row in list_workbench_runs(self.batch)], [result["run_id"]])
        self.assertEqual([e["task"] for e in events if e["type"] == "retry_queued"], ["first"])
        folder = submission.WorkbenchRun(self.batch, result["run_id"]).folder
        self.assertEqual([row["http_status"] for row in read_run_timing(folder)["requests"]
                          if row["task_id"] == "first"], [429, 400])

    def test_idle_queue_persists_across_pause_and_is_sent_after_continue(self):
        pause = Event()

        def on_event(event):
            if event["type"] == "rate_limited":
                pause.set()

        with patch("batch_image.provider.send", side_effect=[
            RATE_LIMIT, *[Response(400, b"{}", None, None)] * 3,
        ]) as send:
            result = submission.execute_run(
                self.batch, self.preview(), self.gateway, on_event=on_event, stop_event=pause,
            )
            run_id = result["run_id"]
            queued = submission.queue_run_retry(self.batch, run_id, ["first"])
            self.assertEqual(queued["counts"].get("retry_pending"), 1)
            self.assertEqual(submission.run_status(self.batch, run_id)["counts"].get("retry_pending"), 1)
            self.assertEqual(send.call_count, 1)
            resumed = submission.resume_run(self.batch, run_id, self.gateway)
        self.assertEqual(resumed["run_id"], run_id)
        self.assertEqual(send.call_count, 4)
        self.assertEqual(resumed["counts"].get("failed"), 3)
        self.assertEqual(len(list_workbench_runs(self.batch)), 1)

    def test_enabling_auto_queues_an_already_observed_safe_failure_and_limits_attempts(self):
        inbox = submission.RunRetryInbox()
        sent = []
        rejected = Response(400, b"{}", None, None)
        ambiguous = Response(429, b"{}", None, "0")

        def send(endpoint, api_key, prepared, timeout):
            prompt = json.loads(prepared[1])["prompt"]
            sent.append(prompt)
            return {"first": RATE_LIMIT, "second": ambiguous, "third": rejected}[prompt]

        def on_event(event):
            if event["type"] == "rate_limited" and event["task"] == "second":
                self.assertFalse(event["state"].get("retry_eligible", False))
                inbox.set_policy(True, 1)

        with patch("batch_image.provider.send", side_effect=send):
            result = submission.execute_run(
                self.batch, self.preview(), self.gateway, on_event=on_event, retry_inbox=inbox,
            )
        self.assertEqual(sent, ["first", "second", "third", "first"])
        rows = {row["id"]: row for row in result["requests"]}
        self.assertEqual(rows["first"]["retry_count"], 1)
        self.assertTrue(rows["first"].get("retry_eligible", False))
        self.assertFalse(rows["second"].get("retry_eligible", False))
        with self.assertRaises(ValueError):
            submission.queue_run_retry(self.batch, result["run_id"], ["first"], max_retries=1)

    def test_not_sent_retry_does_not_consume_budget_and_remains_in_queue(self):
        inbox = submission.RunRetryInbox(enabled=True, max_retries=1)
        pause = Event()
        prepared = []
        make_request = runner.make_request

        def prepare(task):
            prepared.append(task["id"])
            if len(prepared) == 4:
                pause.set()
            return make_request(task)

        rejected = Response(400, b"{}", None, None)
        with patch("batch_image.runner.make_request", side_effect=prepare), patch(
            "batch_image.provider.send", side_effect=[RATE_LIMIT, rejected, rejected, rejected],
        ) as send:
            paused = submission.execute_run(
                self.batch, self.preview(), self.gateway, stop_event=pause, retry_inbox=inbox,
            )
            self.assertEqual(send.call_count, 3)
            first = paused["requests"][0]
            self.assertEqual((first["state"], first["retry_count"]), ("retry_pending", 0))
            resumed = submission.resume_run(self.batch, paused["run_id"], self.gateway)
        self.assertEqual(send.call_count, 4)
        self.assertEqual(resumed["requests"][0]["retry_count"], 1)

    def test_retry_on_finished_run_honors_persisted_cooldown_without_memory(self):
        preview = submission.preview_run(
            self.batch, ["first"], self.gateway.endpoint, self.gateway.discover(), "fixture", "default", 1,
        )
        with patch("batch_image.provider.send", return_value=RATE_LIMIT):
            finished = submission.execute_run(self.batch, preview, self.gateway)
        run_id = finished["run_id"]
        batch = submission.WorkbenchRun(self.batch, run_id)
        deadline = time.time() + 30
        runner.write_json(batch.adaptive_policy, {**finished["scheduler"], "not_before": deadline})
        submission.queue_run_retry(self.batch, run_id, ["first"])
        pause = Event()
        seen = []

        def on_event(event):
            if event["type"] == "started":
                seen.append(event["scheduler"])
                pause.set()

        with patch("batch_image.provider.send") as send:
            status = submission.resume_run(self.batch, run_id, self.gateway, stop_event=pause, on_event=on_event)
            send.assert_not_called()
        self.assertEqual(seen[0]["state"], "cooldown")
        self.assertEqual(seen[0]["not_before"], deadline)
        self.assertEqual(status["counts"]["retry_pending"], 1)

    def test_queued_task_does_not_get_a_child_run_from_legacy_retry(self):
        with patch("batch_image.provider.send", side_effect=[RATE_LIMIT, *[Response(400, b"{}", None, None)] * 2]):
            result = submission.execute_run(self.batch, self.preview(), self.gateway)
        run_id = result["run_id"]
        manual = preview_uncertain_retry(self.batch, run_id, ["first"], self.gateway)
        submission.queue_run_retry(self.batch, run_id, ["first"], max_retries=99)
        with patch("batch_image.provider.send") as send:
            with self.assertRaisesRegex(ValueError, "不再是待核查任务"):
                execute_uncertain_retry(self.batch, manual, self.gateway)
            automatic = execute_auto_retry(self.batch, run_id, self.gateway)
            self.assertEqual(automatic["run_ids"], [])
            send.assert_not_called()

    def test_source_status_does_not_reoffer_task_taken_by_a_child_run(self):
        with patch("batch_image.provider.send", side_effect=[RATE_LIMIT, *[Response(400, b"{}", None, None)] * 4]):
            original = submission.execute_run(self.batch, self.preview(), self.gateway)
            self.assertTrue(original["requests"][0].get("retry_eligible", False))
            manual = preview_uncertain_retry(self.batch, original["run_id"], ["first", "second"], self.gateway)
            child = execute_uncertain_retry(self.batch, manual, self.gateway)

        parent = submission.run_status(self.batch, original["run_id"])
        self.assertEqual([row["id"] for row in parent["requests"] if row.get("superseded")], ["first", "second"])
        self.assertFalse(parent["requests"][0].get("retry_eligible", False))
        self.assertEqual(parent["counts"], {"uncertain": 1, "failed": 2})
        self.assertFalse(any(row.get("superseded") for row in child["requests"]))

        child_run = submission.WorkbenchRun(self.batch, child["run_id"])
        (child_run.folder / "run.json").write_text("bad history", encoding="utf-8")
        unreadable = submission.run_status(self.batch, original["run_id"])
        self.assertFalse(any(row.get("superseded") for row in unreadable["requests"]))
        self.assertFalse(unreadable["requests"][0].get("retry_eligible", False))
        with self.assertRaisesRegex(ValueError, "无法核对.*运行历史"):
            preview_uncertain_retry(self.batch, original["run_id"], ["third"], self.gateway)

    def test_manual_child_run_uses_current_retry_queue_policy(self):
        rejected = Response(400, b"{}", None, None)
        with patch("batch_image.provider.send", return_value=rejected):
            original = submission.execute_run(self.batch, self.preview(), self.gateway)
        manual = preview_uncertain_retry(self.batch, original["run_id"], ["first"], self.gateway)
        inbox = submission.RunRetryInbox(enabled=True, max_retries=1)

        with patch("batch_image.provider.send", side_effect=[RATE_LIMIT, rejected]) as send:
            child = execute_uncertain_retry(self.batch, manual, self.gateway, retry_inbox=inbox)

        self.assertEqual(send.call_count, 2)
        self.assertEqual(child["requests"][0]["retry_count"], 1)
        self.assertEqual(child["requests"][0]["state"], "failed")
        self.assertEqual(len(list_workbench_runs(self.batch)), 2)

    def test_retry_approved_above_default_limit_survives_reload(self):
        with patch("batch_image.provider.send", side_effect=[RATE_LIMIT, *[Response(400, b"{}", None, None)] * 2]):
            result = submission.execute_run(self.batch, self.preview(), self.gateway)
        run_id = result["run_id"]
        run = submission.WorkbenchRun(self.batch, run_id)
        task = run.load()["requests"][0]
        run.set(task, "uncertain", reason="rate_limited", http_status=429, rate_limit_explicit=True, retry_count=5)
        self.assertEqual(submission.RunRetryInbox(max_retries=99).enqueue(run_id, ["first"]), False)
        submission.queue_run_retry(self.batch, run_id, ["first"], max_retries=99)
        with patch("batch_image.provider.send", return_value=Response(400, b"{}", None, None)) as send:
            resumed = submission.resume_run(self.batch, run_id, self.gateway, retry_inbox=submission.RunRetryInbox())
            send.assert_called_once()
        self.assertEqual(resumed["requests"][0]["retry_count"], 6)
        for invalid in (0, 100):
            with self.subTest(max_retries=invalid), self.assertRaises(ValueError):
                submission.RunRetryInbox(max_retries=invalid)
