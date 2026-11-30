import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCRIPT = Path(__file__).resolve().parents[1] / "skills/batch-image/scripts/batch.py"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jMZkAAAAASUVORK5CYII=")
ENCODED = base64.b64encode(PNG).decode()


@contextmanager
def server(callback):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            code, body, headers = callback(self.path, payload, self.headers)
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            for key, value in headers.items():
                self.send_header(key, value)
            try:
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())
            except (BrokenPipeError, ConnectionResetError):
                pass  # 中断用例会主动关闭客户端。

        def log_message(self, *args):
            pass

    class LocalGateway(ThreadingHTTPServer):
        request_queue_size = 64

    with LocalGateway(("127.0.0.1", 0), Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_port}/v1"
        finally:
            httpd.shutdown()
            thread.join()


def ok(n):
    return 200, {"data": [{"b64_json": ENCODED} for _ in range(n)]}, {"x-request-id": "remote-42"}


def task(name, n=1):
    return {"id": name, "operation": "generate", "params": {"model": "test-model", "prompt": name, "n": n}}


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.manifest = self.root / "jobs.json"
        self.batch = self.root / "result"
        self.env = dict(os.environ, BATCH_IMAGE_API_KEY="test-key", PYTHONIOENCODING="utf-8")

    def write(self, *tasks, concurrency=2):
        self.manifest.write_text(json.dumps({"version": 1, "concurrency": concurrency, "requests": tasks}), encoding="utf-8")

    def cli(self, *args, code=0):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *map(str, args)],
            env=self.env, capture_output=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return json.loads(result.stdout) if result.stdout else None

    def preview(self):
        return self.cli("preview", self.manifest, "--batch-dir", self.batch)

    def run_batch(self, confirmation, code=0):
        return self.cli("run", self.manifest, "--batch-dir", self.batch, "--confirm", confirmation, code=code)

    def test_preview_has_no_side_effects_and_confirmation_binds_manifest_and_endpoint(self):
        seen = []
        with server(lambda *args: (seen.append(args) or ok(1))) as endpoint:
            self.env["BATCH_IMAGE_BASE_URL"] = endpoint
            self.write(task("cover", 3))
            preview = self.preview()
            self.assertEqual(preview["requests_total"], 1)
            self.assertEqual(preview["expected_images"], 3)
            self.assertFalse(self.batch.exists())
            self.assertEqual(seen, [])
            self.cli("run", self.manifest, "--batch-dir", self.batch, code=2)
            self.env["BATCH_IMAGE_BASE_URL"] = "http://127.0.0.1:8/v1"
            self.run_batch(preview["confirmation"], code=2)
            self.env["BATCH_IMAGE_BASE_URL"] = endpoint
            self.write(task("changed", 3))
            self.run_batch(preview["confirmation"], code=2)
            self.assertFalse(self.batch.exists())
            self.assertEqual(seen, [])

    def test_reference_content_is_bound_and_original_fields_are_uploaded(self):
        reference = self.root / "reference.png"
        reference.write_bytes(PNG)
        edit = {"id": "edited", "operation": "edit", "params": {"model": "test-model", "prompt": "同一构图", "quality": "high"}, "files": [{"field": "image[]", "path": "reference.png"}]}
        self.write(edit)
        seen = []

        def responder(path, payload, headers):
            seen.append((path, payload, headers.get("Content-Type")))
            return ok(1)

        with server(responder) as endpoint:
            self.env["BATCH_IMAGE_BASE_URL"] = endpoint
            preview = self.preview()
            reference.write_bytes(PNG + b"changed")
            self.run_batch(preview["confirmation"], code=2)
            self.assertEqual(seen, [])
            reference.write_bytes(PNG)
            self.run_batch(self.preview()["confirmation"])
        self.assertEqual(seen[0][0], "/v1/images/edits")
        self.assertTrue(seen[0][2].startswith("multipart/form-data;"))
        self.assertIn(b'name="image[]"', seen[0][1])
        self.assertIn(PNG, seen[0][1])
        self.assertIn("同一构图".encode(), seen[0][1])

    def test_refills_free_slot_without_waiting_for_slow_request(self):
        first = threading.Event()
        third = threading.Event()
        lock = threading.Lock()
        active = peak = 0
        seen = []

        def responder(path, payload, headers):
            nonlocal active, peak
            params = json.loads(payload)
            name = params["prompt"]
            with lock:
                active += 1
                peak = max(active, peak)
                seen.append((name, params["n"], path))
            if name == "slow":
                first.set()
                ready = third.wait(5)
            elif name == "third":
                third.set()
                ready = True
            else:
                ready = first.wait(5)
            with lock:
                active -= 1
            return ok(params["n"]) if ready else (500, {}, {})

        with server(responder) as endpoint:
            self.env["BATCH_IMAGE_BASE_URL"] = endpoint
            self.write(task("slow", 2), task("fast"), task("third"))
            result = self.run_batch(self.preview()["confirmation"])
            self.assertEqual(result["counts"], {"done": 3})
            self.assertEqual(self.cli("resume", self.batch)["counts"], {"done": 3})
        self.assertEqual(peak, 2)
        self.assertEqual(len(seen), 3)
        self.assertIn(("slow", 2, "/v1/images/generations"), seen)
        self.assertEqual((self.batch / "images/slow/001.png").read_bytes(), PNG)
        self.assertEqual((self.batch / "images/slow/002.png").read_bytes(), PNG)

    def test_rate_limit_leaves_pending_and_resume_does_not_repost_unknown_or_partial(self):
        seen = []

        def responder(path, payload, headers):
            name = json.loads(payload)["prompt"]
            seen.append(name)
            if name == "partial":
                return 200, {"data": [{"b64_json": ENCODED}, None, {"b64_json": ENCODED}]}, {}
            if name == "limited":
                return 429, {"message": "do not blindly resend"}, {"Retry-After": "0"}
            return ok(1)

        with server(responder) as endpoint:
            self.env["BATCH_IMAGE_BASE_URL"] = endpoint
            self.write(task("complete"), task("partial", 3), task("limited"), task("next"), concurrency=1)
            result = self.run_batch(self.preview()["confirmation"], code=1)
            self.assertEqual(result["counts"], {"done": 1, "pending": 1, "uncertain": 2})
            self.assertEqual(seen, ["complete", "partial", "limited"])
            self.assertTrue((self.batch / "images/partial/001.png").is_file())
            self.assertFalse((self.batch / "images/partial/002.png").exists())
            self.assertTrue((self.batch / "images/partial/003.png").is_file())
            resumed = self.cli("resume", self.batch, code=1)
            self.assertEqual(resumed["counts"], {"done": 2, "uncertain": 2})
            self.assertEqual(seen, ["complete", "partial", "limited", "next"])

    def test_process_kill_recovers_lock_and_does_not_resend_inflight(self):
        accepted = threading.Event()
        seen = []

        def responder(path, payload, headers):
            name = json.loads(payload)["prompt"]
            seen.append(name)
            if name == "inflight":
                accepted.set()
                return 429, {}, {"Retry-After": "0"}
            return ok(1)

        # Hold the first response until the actual client process has been killed.
        release = threading.Event()

        def held(*args):
            answer = responder(*args)
            if json.loads(args[1])["prompt"] == "inflight":
                release.wait(10)
            return answer

        with server(held) as endpoint:
            self.env["BATCH_IMAGE_BASE_URL"] = endpoint
            self.write(task("inflight"), task("pending"), concurrency=1)
            confirmation = self.preview()["confirmation"]
            proc = subprocess.Popen(
                [sys.executable, "-B", str(SCRIPT), "run", str(self.manifest),
                 "--batch-dir", str(self.batch), "--confirm", confirmation],
                env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                self.assertTrue(accepted.wait(8))
                self.cli("resume", self.batch, code=2)
                proc.kill()
                proc.wait(5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(5)
                release.set()
            resumed = self.cli("resume", self.batch, code=1)
            self.assertEqual(resumed["counts"], {"done": 1, "uncertain": 1})
        self.assertEqual(seen, ["inflight", "pending"])

    def test_missing_state_with_existing_outputs_is_uncertain_and_not_resent(self):
        seen = []

        def responder(path, payload, headers):
            seen.append(json.loads(payload)["prompt"])
            return ok(1)

        with server(responder) as endpoint:
            self.env["BATCH_IMAGE_BASE_URL"] = endpoint
            self.write(task("once"))
            self.run_batch(self.preview()["confirmation"])
            (self.batch / "requests" / "once.json").unlink()
            resumed = self.cli("resume", self.batch, code=1)
        self.assertEqual(resumed["counts"], {"uncertain": 1})
        self.assertEqual(seen, ["once"])

    def test_cli_sends_24_concurrently_and_persists_performance(self):
        ready = threading.Barrier(24)

        def responder(path, payload, headers):
            try:
                ready.wait(12)
            except threading.BrokenBarrierError:
                return 500, {}, {}
            return ok(json.loads(payload)["n"])

        with server(responder) as endpoint:
            self.env["BATCH_IMAGE_BASE_URL"] = endpoint
            self.write(task("too-high"), concurrency=25)
            self.cli("preview", self.manifest, "--batch-dir", self.batch, code=2)
            self.write(*(task(f"job-{i}", 2 if i == 0 else 1) for i in range(24)), concurrency=24)
            preview = self.preview()
            self.assertEqual((preview["concurrency"], preview["requests_total"], preview["expected_images"]), (24, 24, 25))
            result = self.run_batch(preview["confirmation"])
        stats = result["performance"]
        self.assertEqual(result["counts"], {"done": 24})
        self.assertEqual(stats["configured_concurrency"], 24)
        self.assertEqual(stats["effective_concurrency"], 24)
        self.assertEqual(stats["peak_http_requests"], 24)
        self.assertEqual(stats["attempted_requests"], 24)
        self.assertEqual(stats["saved_images"], 25)
        self.assertEqual(stats["http_status_counts"], {"200": 24})
        self.assertGreater(stats["images_per_minute"], 0)
        self.assertGreaterEqual(stats["p95_request_seconds"], stats["p50_request_seconds"])
        self.assertEqual(json.loads((self.batch / "performance.json").read_text("utf-8")), stats)
        self.assertEqual(self.cli("status", self.batch)["performance"], stats)
        self.assertEqual(self.cli("resume", self.batch)["performance"], stats)

    def test_rate_limit_honors_cooldown_and_reduces_cap_on_resume(self):
        initial = threading.Barrier(4)
        resumed_pair = threading.Barrier(2)
        seen = []
        seen_lock = threading.Lock()

        def responder(path, payload, headers):
            name = json.loads(payload)["prompt"]
            with seen_lock:
                seen.append(name)
            if name.startswith("limit-"):
                initial.wait(8)
                return 429, {}, {"Retry-After": "600"}
            resumed_pair.wait(8)
            return ok(1)

        with server(responder) as endpoint:
            self.env["BATCH_IMAGE_BASE_URL"] = endpoint
            self.write(*(task(f"limit-{i}") for i in range(4)), task("later-0"), task("later-1"), concurrency=4)
            stopped = self.run_batch(self.preview()["confirmation"], code=1)
            self.assertEqual(stopped["counts"], {"pending": 2, "uncertain": 4})
            self.assertEqual(stopped["next_concurrency"], 2)
            self.assertGreater(stopped["resume_after_seconds"], 550)
            self.assertEqual(stopped["performance"]["rate_limited_requests"], 4)
            self.assertEqual(self.cli("resume", self.batch, code=1)["performance"], stopped["performance"])
            self.assertEqual(len(seen), 4)

            # 模拟等待时间已到，不延长测试。
            cooldown_file = self.batch / "cooldown.json"
            cooldown = json.loads(cooldown_file.read_text("utf-8"))
            cooldown["not_before"] = 0
            cooldown_file.write_text(json.dumps(cooldown), encoding="utf-8")
            finished = self.cli("resume", self.batch, code=1)
            self.assertEqual(finished["counts"], {"done": 2, "uncertain": 4})
            self.assertEqual(finished["performance"]["effective_concurrency"], 2)
            self.assertEqual(finished["performance"]["peak_http_requests"], 2)
            self.assertEqual(finished["performance"]["http_status_counts"], {"200": 2})
            self.assertEqual(finished["performance"]["attempted_requests"], 2)
            self.assertCountEqual(seen, [*(f"limit-{i}" for i in range(4)), "later-0", "later-1"])

    def test_rejects_unsafe_or_ambiguous_inputs_before_sending(self):
        self.env["BATCH_IMAGE_BASE_URL"] = "http://127.0.0.1:8/v1"
        for jobs in [
            (task("../escape"),),
            (task("task"), task("TASK")),
            (task("CON"),),
            (task("task", True),),
            (dict(task("task"), depends_on=["other"]),),
            (dict(task("task"), params={"model": "test", "prompt": "x", "stream": True}),),
        ]:
            with self.subTest(jobs=jobs):
                self.write(*jobs)
                self.cli("preview", self.manifest, "--batch-dir", self.batch, code=2)
        self.assertFalse(self.batch.exists())


if __name__ == "__main__":
    unittest.main()
