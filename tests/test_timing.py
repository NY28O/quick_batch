from pathlib import Path
import sys
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))

from batch_image import runner
from batch_image.submission import WorkbenchRun
from batch_image.timing import TimingLog, read_batch_timing, read_run_timing


class FakeClock:
    def __init__(self):
        self.now = 1_800_000_000
        self.tick = 0

    def advance(self, value):
        self.now += value
        self.tick += value


class TimingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.batch = Path(temporary.name) / "batch"
        self.run = self.batch / "runs" / ("1" * 32)
        self.run.mkdir(parents=True)
        self.clock = FakeClock()

    def log(self, *, previously=()):
        return TimingLog(self.run, batch_dir=self.batch, run_id=self.run.name,
                         wall_clock=lambda: self.clock.now, monotonic=lambda: self.clock.tick,
                         previously=previously)

    def test_pause_resume_and_rate_limit_account_for_disjoint_time(self):
        log = self.log()
        log.start(concurrency=4)
        self.clock.advance(4)
        log.state("rate_limited", concurrency=2, reason="rate_limit_reduced")
        self.clock.advance(2)  # 在途收尾。
        log.state("cooldown", concurrency=2, phase="cooldown", not_before=self.clock.now + 4)
        self.clock.advance(1)
        log.finish("paused", concurrency=2, reason="manual")
        self.clock.advance(9)
        log = self.log()
        log.start(concurrency=3)
        self.clock.advance(3)
        log.finish("finished", concurrency=3)
        summary = read_run_timing(self.run)
        self.assertEqual(summary["elapsed_seconds"], 19)
        self.assertEqual(summary["active_seconds"], 9)
        self.assertEqual(summary["cooldown_seconds"], 1)
        self.assertEqual(summary["paused_seconds"], 9)
        self.assertEqual(summary["unobserved_seconds"], 0)
        self.assertEqual(summary["session_count"], 2)
        self.assertEqual(summary["configured_peak_concurrency"], 4)
        self.assertTrue(summary["started_at"].endswith("Z"))
        self.assertTrue(summary["ended_at"].endswith("Z"))
        self.assertEqual(read_batch_timing(self.batch)["active_seconds"], 9)
        self.assertTrue((self.batch / "timing.json").is_file())
        self.assertTrue((self.run / "timing.json").is_file())

    def test_incomplete_session_keeps_unknown_gap_and_request_separate(self):
        log = self.log()
        log.start(concurrency=2)
        self.clock.advance(2)
        attempt = log.dispatch("picture", 2, 1)
        log.request(attempt, "http_started")
        self.clock.advance(3)
        log.state("heartbeat", concurrency=2)
        self.assertIsNone(read_run_timing(self.run)["ended_at"])
        evidence = self.run / "timing-events.jsonl"
        with evidence.open("ab") as handle:
            handle.write(b'{"tor')
        self.clock.advance(7)
        log = self.log(previously=({"id": "picture", "state": "uncertain",
                                    "reason": "previous_process_interrupted"},))
        log.start(concurrency=1)
        log.finish("finished", concurrency=1)
        summary = read_run_timing(self.run)
        self.assertEqual(summary["unobserved_seconds"], 7)
        self.assertEqual(summary["interrupted_sessions"], 1)
        self.assertEqual(summary["uncertain_requests"], 1)
        self.assertIsNone(summary["requests"][0]["ended_at"])
        self.assertEqual(summary["requests"][0]["state"], "uncertain")
        self.assertEqual(summary["output_images"], 0)

    def test_average_divides_successful_request_time_by_outputs_and_separates_partial_results(self):
        log = self.log()
        log.start(concurrency=2)
        first = log.dispatch("first", 2, 1)
        first_partial = log.dispatch("partial", 2, 2)
        log.request(first, "preparing")
        log.request(first, "http_started")
        log.request(first_partial, "http_started")
        self.clock.advance(3)
        log.request(first_partial, "http_ended")
        log.result(first_partial, "uncertain", {"saved_images": 1, "reason": "partial"})
        self.clock.advance(1)
        log.request(first, "http_ended")
        log.request(first, "outputs_finished")
        log.result(first, "done", {"saved_images": 2, "http_status": 200})
        second = log.dispatch("second", 2, 1)
        rejected = log.dispatch("rejected", 2, 2)
        log.request(second, "http_started")
        log.request(rejected, "http_started")
        self.clock.advance(1)
        log.request(rejected, "http_ended")
        log.result(rejected, "failed", {"http_status": 400})
        self.clock.advance(5)
        log.request(second, "http_ended")
        log.result(second, "done", {"saved_images": 1})
        log.finish("finished", concurrency=2)
        summary = read_run_timing(self.run)
        self.assertEqual(summary["avg_image_seconds"], 10 / 3)
        self.assertEqual(summary["timed_output_images"], 3)
        self.assertEqual(summary["output_images"], 4)
        self.assertEqual(summary["partial_output_images"], 1)
        self.assertEqual(summary["completed_requests"], 2)
        self.assertEqual(summary["failed_requests"], 1)
        self.assertEqual(summary["uncertain_requests"], 1)
        self.assertEqual(summary["peak_http_requests"], 2)
        self.assertEqual(summary["requests"][0]["http_seconds"], 4)

    def test_legacy_cli_records_worker_phases_and_result(self):
        path = self.batch / "cli"
        batch = runner.Batch(path)
        task = {"id": "mocked", "operation": "generate", "files": [],
                "params": {"model": "local-mock", "prompt": "示例"}}
        plan = {"batch_dir": str(path), "endpoint": "http://127.0.0.1:1/v1",
                "concurrency": 1, "requests": [task]}
        batch.init(plan)
        with patch.object(runner.provider, "send", return_value=runner.provider.Response(
            400, b"", None, None
        )) as send:
            runner.schedule(batch, plan, "mock")
        send.assert_called_once()
        summary = read_run_timing(path)
        self.assertEqual(summary["failed_requests"], 1)
        self.assertEqual(summary["session_count"], 1)
        timestamps = summary["requests"][0]["timestamps"]
        self.assertLessEqual(timestamps["preparing"], timestamps["http_started"])
        self.assertLessEqual(timestamps["http_started"], timestamps["http_ended"])
        self.assertIsNotNone(summary["ended_at"])

    def test_adaptive_resume_records_only_new_requests_and_preserves_prior_output_count(self):
        batch = WorkbenchRun(self.batch, self.run.name)
        tasks = [{"id": key, "operation": "generate", "files": [],
                  "params": {"model": "local-mock", "prompt": key}} for key in ("first", "second")]
        plan = {"batch_dir": str(self.run), "endpoint": "http://127.0.0.1:1/v1",
                "concurrency": 1, "requests": tasks}
        batch.init(plan)
        stop = Event()

        def pause(event):
            if event.get("state", {}).get("state") == "failed":
                stop.set()

        with patch.object(runner.provider, "send", return_value=runner.provider.Response(
            400, b"", None, None
        )) as send:
            first = runner.schedule(batch, plan, "mock", adaptive=True, stop_event=stop, on_event=pause)
            first_timing = read_run_timing(self.run)
            self.assertEqual(first["counts"], {"failed": 1, "pending": 1})
            self.assertIsNone(first_timing["ended_at"])
            self.assertEqual(first_timing["failed_requests"], 1)
            time.sleep(0.02)
            runner.schedule(batch, plan, "mock", adaptive=True)
        self.assertEqual(send.call_count, 2)
        summary = read_run_timing(self.run)
        self.assertEqual(summary["failed_requests"], 2)
        self.assertEqual([item["task_id"] for item in summary["requests"]], ["first", "second"])
        self.assertEqual(summary["session_count"], 2)
        self.assertGreaterEqual(summary["paused_seconds"], 0.02)
        self.assertIsNotNone(summary["ended_at"])

    def test_uncommitted_worker_result_is_never_counted_as_a_failed_request_after_resume(self):
        path = self.batch / "cli"
        batch = runner.Batch(path)
        task = {"id": "mocked", "operation": "generate", "files": [],
                "params": {"model": "local-mock", "prompt": "示例"}}
        plan = {"batch_dir": str(path), "endpoint": "http://127.0.0.1:1/v1",
                "concurrency": 1, "requests": [task]}
        batch.init(plan)
        original_set = batch.set

        def interrupted(task, state, **details):
            if state == "failed":
                raise OSError("cannot commit status")
            original_set(task, state, **details)

        with patch.object(batch, "set", side_effect=interrupted), patch.object(
            runner.provider, "send", return_value=runner.provider.Response(400, b"", None, None)
        ) as send:
            with self.assertRaises(OSError):
                runner.schedule(batch, plan, "mock")
            self.assertEqual(batch.get(task)["state"], "sending")
            self.assertEqual(read_run_timing(path)["failed_requests"], 0)
            runner.schedule(batch, plan, "mock")
        send.assert_called_once()
        summary = read_run_timing(path)
        self.assertEqual(summary["failed_requests"], 0)
        self.assertEqual(summary["uncertain_requests"], 1)
        self.assertIsNone(summary["requests"][0]["ended_at"])
        self.assertIsNotNone(summary["ended_at"])

    def test_legacy_and_missing_old_records_do_not_create_or_inflate_precise_timings(self):
        old_run = self.batch / "runs" / ("2" * 32)
        missing_run = self.batch / "runs" / ("3" * 32)
        for path in (old_run, missing_run):
            path.mkdir()
            runner.write_json(path / "run.json", {"run_id": path.name})
        runner.write_json(old_run / "performance.json", {
            "wall_seconds": 45, "p50_request_seconds": 16, "saved_images": 2,
            "completed_requests": 2, "peak_http_requests": 7,
        })
        old = read_run_timing(old_run)
        self.assertEqual(old["coverage"], "legacy")
        self.assertEqual(old["legacy_performance"]["wall_seconds"], 45)
        self.assertIsNone(old["elapsed_seconds"])
        self.assertIsNone(old["avg_image_seconds"])
        self.assertEqual(read_run_timing(missing_run)["coverage"], "missing")
        self.assertIsNone(read_run_timing(self.batch / "not-a-run"))
        self.assertFalse((old_run / "timing.json").exists())

        log = self.log()
        log.start(concurrency=1)
        self.clock.advance(7)
        log.finish("finished", concurrency=1)
        combined = read_batch_timing(self.batch)
        self.assertEqual(combined["coverage"], "partial")
        self.assertEqual(combined["run_count"], 3)
        self.assertEqual(combined["timed_run_count"], 1)
        self.assertEqual(combined["legacy_run_count"], 1)
        self.assertEqual(combined["missing_run_count"], 1)
        self.assertEqual(combined["elapsed_seconds"], 7)
        self.assertEqual(combined["active_seconds"], 7)


if __name__ == "__main__":
    unittest.main()
