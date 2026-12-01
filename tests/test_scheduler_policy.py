import unittest

import json
from pathlib import Path
import sys
import tempfile
import threading
import time

from tests.test_batch import ok, server

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))

from batch_image.runner import AdaptiveSchedulerPolicy, retry_wait
from batch_image import runner


class AdaptiveSchedulerPolicyTests(unittest.TestCase):
    def test_starts_with_two_routes_and_grows_after_eight_successes(self):
        policy = AdaptiveSchedulerPolicy(executor_limit=24, gateway_limit=10, user_limit=6)
        self.assertEqual(policy.current, 2)
        self.assertEqual(policy.limit, 6)
        for _ in range(7):
            policy.success()
        self.assertEqual(policy.current, 2)
        policy.success()
        self.assertEqual(policy.current, 3)
        self.assertEqual(policy.success_streak, 0)

    def test_rate_limit_stops_dispatch_halves_and_uses_retry_after_fallback(self):
        policy = AdaptiveSchedulerPolicy(executor_limit=24, start=8)
        result = policy.rate_limited(None)
        self.assertTrue(result["stop_dispatch"])
        self.assertEqual(policy.current, 4)
        self.assertEqual(result["cooldown_seconds"], 15)
        policy.clear_pause()
        result = policy.rate_limited(30)
        self.assertEqual(result["cooldown_seconds"], 30)
        self.assertEqual(policy.current, 2)
        policy.clear_pause()
        result = policy.rate_limited("bad")
        self.assertEqual(result["cooldown_seconds"], 60)
        self.assertEqual(policy.current, 1)

    def test_manual_pause_does_not_clear_on_cooldown_expiry(self):
        policy = AdaptiveSchedulerPolicy(executor_limit=24)
        policy.pause_manual()
        self.assertTrue(policy.paused)
        policy.clear_pause()
        self.assertTrue(policy.paused)
        policy.resume_manual()
        self.assertFalse(policy.paused)

    def test_uncertain_is_never_a_success_or_retry_signal(self):
        policy = AdaptiveSchedulerPolicy(executor_limit=24)
        policy.uncertain()
        self.assertEqual(policy.success_streak, 0)
        self.assertEqual(policy.current, 2)

    def test_retry_wait_falls_back_to_fifteen_seconds_for_invalid_value(self):
        self.assertEqual(retry_wait(None), 15)
        self.assertEqual(retry_wait("not-a-date"), 15)


class AdaptiveSchedulerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.batch = runner.Batch(Path(temporary.name) / "run")

    def initialize(self, endpoint, count=10):
        plan = {"endpoint": endpoint, "batch_dir": str(self.batch.folder), "concurrency": 6,
                "requests": [{"id": f"job-{n}", "operation": "generate", "files": [],
                              "params": {"model": "m", "prompt": str(n)}} for n in range(count)]}
        self.batch.init(plan)
        return plan

    def test_cooldown_recovers_untouched_requests_three_times_then_stops(self):
        seen = []

        def reply(path, body, headers):
            seen.append(json.loads(body)["prompt"])
            return 429, {}, {"Retry-After": "0"}

        with server(reply) as endpoint:
            plan = self.initialize(endpoint)
            events = []
            report = runner.schedule(self.batch, plan, "local", adaptive=True, gateway_cap=1,
                                     on_event=events.append)
            self.assertEqual(report["scheduler"]["state"], "paused")
            self.assertEqual(report["scheduler"]["reason"], "rate_limit_exhausted")
            self.assertEqual(report["scheduler"]["rate_limit_recoveries"], 3)
            self.assertEqual(report["counts"], {"uncertain": 4, "pending": 6})
            self.assertEqual(seen, ["0", "1", "2", "3"])
            self.assertEqual(sum(event["type"] == "cooldown" for event in events), 3)

    def test_manual_pause_drains_inflight_and_resume_skips_done_and_uncertain(self):
        sent = []
        stop = threading.Event()

        def reply(path, body, headers):
            item = json.loads(body)["prompt"]
            sent.append(item)
            if item == "1":
                stop.set()
                return 504, {}, {}
            return ok(1)

        with server(reply) as endpoint:
            plan = self.initialize(endpoint, 4)
            first = runner.schedule(self.batch, plan, "local", adaptive=True, gateway_cap=1, stop_event=stop)
            self.assertEqual(first["scheduler"]["reason"], "manual")
            self.assertEqual(first["counts"], {"done": 1, "uncertain": 1, "pending": 2})
            self.assertEqual(runner.adaptive_status(self.batch, plan, gateway_cap=1)["scheduler"]["state"],
                             "paused")
            resumed = runner.schedule(self.batch, plan, "local", adaptive=True, gateway_cap=1)
            self.assertEqual(resumed["counts"], {"done": 3, "uncertain": 1})
            self.assertEqual(sent, ["0", "1", "2", "3"])

    def test_three_service_failures_pause_dispatch(self):
        with server(lambda *args: (503, {}, {})) as endpoint:
            plan = self.initialize(endpoint, 4)
            report = runner.schedule(self.batch, plan, "local", adaptive=True, gateway_cap=1)
            self.assertEqual(report["scheduler"]["reason"], "service_errors")
            self.assertEqual(report["counts"], {"uncertain": 3, "pending": 1})

    def test_cooldown_does_not_clear_manual_pause(self):
        stop = threading.Event()

        def on_event(event):
            if event["type"] == "cooldown":
                stop.set()

        with server(lambda *args: (429, {}, {"Retry-After": "2"})) as endpoint:
            plan = self.initialize(endpoint, 4)
            result = runner.schedule(self.batch, plan, "local", adaptive=True, gateway_cap=1,
                                     stop_event=stop, on_event=on_event)
            self.assertEqual(result["scheduler"]["reason"], "manual")
            self.assertGreater(result["scheduler"]["not_before"], time.time())
            self.assertEqual(result["counts"], {"uncertain": 1, "pending": 3})

    def test_eight_successes_raise_real_http_concurrency_from_two_to_three(self):
        first_pair = threading.Barrier(2)
        third_lane = threading.Barrier(3)
        both_started = threading.Event()
        three_started = threading.Event()

        def reply(path, body, headers):
            number = int(json.loads(body)["prompt"])
            try:
                if number < 2:
                    first_pair.wait(4)
                    both_started.set()
                elif 8 <= number < 11:
                    third_lane.wait(4)
                    three_started.set()
            except threading.BrokenBarrierError:
                return 503, {}, {}
            return ok(1)

        with server(reply) as endpoint:
            plan = self.initialize(endpoint, 15)
            events = []
            result = runner.schedule(self.batch, plan, "local", adaptive=True, gateway_cap=3,
                                     on_event=events.append)
        self.assertTrue(both_started.is_set())
        self.assertTrue(three_started.is_set())
        self.assertEqual(result["counts"], {"done": 15})
        self.assertEqual(result["performance"]["peak_http_requests"], 3)
        increased, = [event for event in events if event["type"] == "increased"]
        self.assertEqual(increased["counts"]["done"], 8)

    def test_simultaneous_429s_halve_only_once_before_resuming(self):
        first_wave = threading.Barrier(6)
        sent = []

        def reply(path, body, headers):
            number = int(json.loads(body)["prompt"])
            sent.append(number)
            if number < 6:
                try:
                    first_wave.wait(4)
                except threading.BrokenBarrierError:
                    return 503, {}, {}
            if number in (0, 1):
                return 429, {}, {"Retry-After": "0"}
            return ok(1)

        with server(reply) as endpoint:
            plan = self.initialize(endpoint)
            policy = AdaptiveSchedulerPolicy(executor_limit=6, start=6)
            runner.write_json(self.batch.adaptive_policy, policy.snapshot())
            events = []
            result = runner.schedule(self.batch, plan, "local", adaptive=True, on_event=events.append)
        self.assertEqual(result["counts"], {"done": 8, "uncertain": 2})
        self.assertEqual(sorted(sent), list(range(10)))
        cooldown, = [event for event in events if event["type"] == "cooldown"]
        self.assertEqual(cooldown["scheduler"]["concurrency"], 3)
        self.assertNotIn("sending", cooldown["counts"])

    def test_interrupted_inflight_is_reported_without_sending_again(self):
        seen = []

        def reply(path, body, headers):
            seen.append(json.loads(body)["prompt"])
            return ok(1)

        with server(reply) as endpoint:
            plan = self.initialize(endpoint, 2)
            self.batch.set(plan["requests"][0], "sending")
            saved = AdaptiveSchedulerPolicy(executor_limit=6).snapshot()
            runner.write_json(self.batch.adaptive_policy, {**saved, "state": "running"})
            interrupted = runner.adaptive_status(self.batch, plan)
            self.assertEqual(interrupted["counts"], {"uncertain": 1, "pending": 1})
            self.assertEqual(interrupted["requests"][0]["reason"], "previous_process_interrupted")
            result = runner.schedule(self.batch, plan, "local", adaptive=True)
        self.assertEqual(result["counts"], {"uncertain": 1, "done": 1})
        self.assertEqual(seen, ["1"])

    def test_active_run_preserves_inflight_status(self):
        readings = []

        with server(lambda *args: ok(1)) as endpoint:
            plan = self.initialize(endpoint, 1)

            def recorder(event):
                if event["type"] == "submitted":
                    readings.append(runner.adaptive_status(self.batch, plan))

            runner.schedule(self.batch, plan, "local", adaptive=True, on_event=recorder)
        live, = readings
        self.assertEqual(live["scheduler"]["state"], "running")
        self.assertEqual(live["counts"], {"sending": 1})


if __name__ == "__main__":
    unittest.main()
