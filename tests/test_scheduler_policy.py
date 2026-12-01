import unittest

import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch

from tests.test_batch import ok, server

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))

from batch_image.runner import AdaptiveSchedulerPolicy, retry_wait
from batch_image import runner


class AdaptiveSchedulerPolicyTests(unittest.TestCase):
    def test_grows_after_eight_successes_when_below_the_limit(self):
        policy = AdaptiveSchedulerPolicy(executor_limit=24, gateway_limit=10, user_limit=6, start=2)
        self.assertEqual(policy.current, 2)
        self.assertEqual(policy.limit, 6)
        for _ in range(7):
            policy.success()
        self.assertEqual(policy.current, 2)
        policy.success()
        self.assertEqual(policy.current, 3)
        self.assertEqual(policy.success_streak, 0)

    def test_isolated_429s_do_not_lower_concurrency_or_exhaust_recovery(self):
        policy = AdaptiveSchedulerPolicy(executor_limit=24, start=8)
        with patch.object(runner.time, 'time', side_effect=[100, 816.2, 1062.2]):
            for header in (None, '30', 'bad'):
                result = policy.rate_limited(header)
                self.assertEqual(result['cooldown_seconds'], 30 if header == '30' else 8)
                self.assertEqual(policy.current, 8)
                self.assertEqual(policy.state, 'cooldown')
                policy.clear_pause()
        self.assertEqual(policy.rate_limit_recoveries, 0)

    def test_second_429_within_sixty_seconds_lowers_concurrency(self):
        policy = AdaptiveSchedulerPolicy(executor_limit=24, start=8)
        with patch.object(runner.time, 'time', side_effect=[100, 160]):
            result = policy.rate_limited(None)
            self.assertTrue(result['stop_dispatch'])
            self.assertEqual(policy.current, 8)
            policy.clear_pause()
            result = policy.rate_limited('30')
        self.assertEqual(policy.current, 4)
        self.assertEqual(policy.reason, 'rate_limit_reduced')
        self.assertEqual(result['cooldown_seconds'], 30)

    def test_explicit_limit_lowers_concurrency_on_first_signal(self):
        policy = AdaptiveSchedulerPolicy(executor_limit=24, start=8)
        result = policy.rate_limited(None, explicit=True)
        self.assertTrue(result["stop_dispatch"])
        self.assertEqual(policy.current, 4)
        self.assertEqual(result["cooldown_seconds"], 15)

    def test_manual_pause_does_not_clear_on_cooldown_expiry(self):
        policy = AdaptiveSchedulerPolicy(executor_limit=24)
        policy.pause_manual()
        self.assertTrue(policy.paused)
        policy.clear_pause()
        self.assertTrue(policy.paused)
        policy.resume_manual()
        self.assertFalse(policy.paused)

    def test_uncertain_is_never_a_success_or_retry_signal(self):
        policy = AdaptiveSchedulerPolicy(executor_limit=24, start=2)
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

    def initialize(self, endpoint, count=10, *, concurrency=6):
        plan = {"endpoint": endpoint, "batch_dir": str(self.batch.folder), "concurrency": concurrency,
                "requests": [{"id": f"job-{n}", "operation": "generate", "files": [],
                              "params": {"model": "m", "prompt": str(n)}} for n in range(count)]}
        self.batch.init(plan)
        return plan

    def test_new_run_starts_at_twenty_four_and_opens_all_slots(self):
        wave = threading.Barrier(24)

        def reply(*args):
            try:
                wave.wait(8)
            except threading.BrokenBarrierError:
                return 503, {}, {}
            return ok(1)

        with server(reply) as endpoint:
            plan = self.initialize(endpoint, 24, concurrency=24)
            report = runner.schedule(self.batch, plan, "local", adaptive=True)
        self.assertEqual(report["counts"], {"done": 24})
        self.assertEqual(report["performance"]["peak_http_requests"], 24)

    def test_explicit_resume_keeps_cooldown_caps_concurrency_and_skips_sent_rows(self):
        sent = []

        def reply(path, body, headers):
            sent.append((json.loads(body)["prompt"], time.time()))
            return ok(1)

        with server(reply) as endpoint:
            plan = self.initialize(endpoint, 5, concurrency=24)
            self.batch.set(plan["requests"][0], "done")
            self.batch.set(plan["requests"][1], "uncertain", reason="rate_limited")
            deadline = time.time() + 0.7
            saved = AdaptiveSchedulerPolicy(executor_limit=24, start=1).snapshot()
            saved.pop("last_rate_limit_at")
            runner.write_json(self.batch.adaptive_policy, {**saved, "state": "paused", "reason": "manual",
                                                           "not_before": deadline, "success_streak": 6,
                                                           "rate_limit_recoveries": 3})
            events = []
            report = runner.schedule(self.batch, plan, "local", adaptive=True, gateway_cap=3,
                                     resume_concurrency=24, on_event=events.append)

        self.assertEqual(events[0]["scheduler"]["state"], "cooldown")
        self.assertEqual(events[0]["scheduler"]["concurrency"], 3)
        self.assertEqual(events[0]["scheduler"]["success_streak"], 0)
        self.assertEqual(events[0]["scheduler"]["rate_limit_recoveries"], 0)
        self.assertEqual(events[0]["scheduler"]["not_before"], deadline)
        self.assertEqual(sorted(item for item, _ in sent), ["2", "3", "4"])
        self.assertTrue(all(at >= deadline for _, at in sent))
        self.assertEqual(report["counts"], {"done": 4, "uncertain": 1})

    def test_resume_without_override_keeps_saved_concurrency_and_streak(self):
        with server(lambda *args: ok(1)) as endpoint:
            plan = self.initialize(endpoint, 2, concurrency=24)
            saved = AdaptiveSchedulerPolicy(executor_limit=24, start=1).snapshot()
            runner.write_json(self.batch.adaptive_policy, {**saved, "state": "paused", "reason": "manual",
                                                           "success_streak": 2})
            events = []
            runner.schedule(self.batch, plan, "local", adaptive=True, on_event=events.append)
        self.assertEqual(events[0]["scheduler"]["concurrency"], 1)
        self.assertEqual(events[0]["scheduler"]["success_streak"], 2)

    def test_repeated_429s_exhaust_three_reducing_rounds_without_resending(self):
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
            self.assertEqual(report["counts"], {"uncertain": 5, "pending": 5})
            self.assertEqual(seen, ["0", "1", "2", "3", "4"])
            self.assertEqual(sum(event["type"] == "cooldown" for event in events), 4)

    def test_structured_limit_signal_and_generic_generation_error_take_different_paths(self):
        for code, expected_next, expected_reason in (('image_generation_error', 6, 'rate_limit'),
                                                     ('concurrency_limit_exceeded', 3, 'rate_limit_reduced')):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                self.batch = runner.Batch(Path(directory) / 'run')
                stop = threading.Event()

                def on_event(event):
                    if event['type'] == 'rate_limited':
                        stop.set()

                def reply(*args):
                    return 429, {'error': {'code': code}}, {'Retry-After': '12'}

                with server(reply) as endpoint:
                    plan = self.initialize(endpoint, 10)
                    events = []

                    def record(event):
                        events.append(event)
                        on_event(event)

                    result = runner.schedule(self.batch, plan, 'local', adaptive=True,
                                             stop_event=stop, on_event=record)
                first = next(event for event in events if event['type'] == 'rate_limited')
                self.assertEqual(first['scheduler']['concurrency'], expected_next)
                self.assertEqual(first['scheduler']['reason'], expected_reason)
                self.assertGreater(result['scheduler']['not_before'], time.time())
                self.assertEqual(first['state']['reason'], 'rate_limited')
                self.assertEqual(first['state'].get('rate_limit_explicit', False), expected_next == 3)

    def test_recent_429_is_preserved_across_manual_resume(self):
        sent = []
        stop = threading.Event()

        def reply(path, body, headers):
            n = json.loads(body)['prompt']
            sent.append(n)
            return (429, {}, {'Retry-After': '0'}) if n in ('0', '1') else ok(1)

        def pause_on_429(event):
            if event['type'] == 'rate_limited':
                stop.set()

        with server(reply) as endpoint:
            plan = self.initialize(endpoint, 3)
            first = runner.schedule(self.batch, plan, 'local', adaptive=True, gateway_cap=1,
                                    stop_event=stop, on_event=pause_on_429)
            events = []
            result = runner.schedule(self.batch, plan, 'local', adaptive=True, gateway_cap=1,
                                     on_event=events.append)
        self.assertEqual(first['scheduler']['reason'], 'manual')
        self.assertEqual(first['scheduler']['rate_limit_recoveries'], 0)
        self.assertIn('rate_limit_reduced', [event['scheduler']['reason'] for event in events])
        self.assertEqual(result['counts'], {'uncertain': 2, 'done': 1})
        self.assertEqual(sent, ['0', '1', '2'])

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

    def test_eight_successes_raise_resumed_http_concurrency_from_two_to_three(self):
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
            saved = AdaptiveSchedulerPolicy(executor_limit=6, gateway_limit=3, start=2).snapshot()
            runner.write_json(self.batch.adaptive_policy, {**saved, "state": "paused", "reason": "manual"})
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
            if number in (0, 1, 2):
                return 429, {}, {"Retry-After": "0"}
            return ok(1)

        with server(reply) as endpoint:
            plan = self.initialize(endpoint)
            policy = AdaptiveSchedulerPolicy(executor_limit=6, start=6)
            runner.write_json(self.batch.adaptive_policy, policy.snapshot())
            events = []
            result = runner.schedule(self.batch, plan, "local", adaptive=True, on_event=events.append)
        self.assertEqual(result["counts"], {"done": 7, "uncertain": 3})
        self.assertEqual(sorted(sent), list(range(10)))
        cooldown, = [event for event in events if event["type"] == "cooldown"]
        self.assertEqual(cooldown["scheduler"]["concurrency"], 3)
        self.assertEqual(cooldown["scheduler"]["rate_limit_recoveries"], 1)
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
