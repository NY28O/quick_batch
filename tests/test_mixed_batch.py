import base64
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import re
import sys
import tempfile
from threading import Thread
import unittest

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))
from batch_image.capabilities import Gateway
from batch_image.submission import WorkbenchRun, _task, execute_run, preview_run, resume_run
from batch_image.workbench import create_candidate_snapshot, create_run_snapshot


class MixedBatchTest(unittest.TestCase):
    def test_shared_edits_send_both_frozen_files_only_when_unchanged(self):
        posts = []
        response = None

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.reply(json.dumps({"data": [{"id": "fixture"}]}).encode())

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                posts.append((self.path, body))
                self.reply(response)

            def reply(self, content):
                self.send_response(200)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *_):
                pass

        with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            root = Path(temp).resolve()
            source = root / "source"
            source.mkdir()
            original = source / "original.png"
            reference = root / "reference.png"
            Image.new("RGB", (3, 4)).save(original)
            Image.new("RGB", (5, 6)).save(reference)
            original_bytes, reference_bytes = original.read_bytes(), reference.read_bytes()
            response = json.dumps({"data": [{"b64_json": base64.b64encode(original_bytes).decode()}]}).encode()
            batch = root / "batch"
            create_candidate_snapshot(source, [
                {"id": "one", "path": original.name, "group_kind": "shared", "reference_path": str(reference)},
            ], {"prompt": "fixture"}, batch)
            gateway = Gateway(f"http://127.0.0.1:{server.server_port}/v1", "fixture")
            from batch_image.capabilities import Catalog
            catalog = Catalog({"fixture": {"id": "fixture"}}, source="gateway")
            preview = preview_run(batch, ["one"], gateway.endpoint, catalog, "fixture", "default", 1)
            self.assertFalse(posts)
            self.assertFalse((batch / "runs").exists())
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
            thread.start()
            try:
                for path, data, role in ((original, original_bytes, "候选原图"),
                                         (reference, reference_bytes, "候选共用参考图")):
                    with self.subTest(role=role):
                        Image.new("RGB", (7, 8)).save(path)
                        try:
                            with self.assertRaisesRegex(ValueError, f"{role}已变更：one"):
                                execute_run(batch, preview, gateway)
                            self.assertFalse(posts)
                        finally:
                            path.write_bytes(data)
                self.assertEqual(execute_run(batch, preview, gateway)["counts"], {"done": 1})
                [(route, body)] = posts
                self.assertEqual(route, "/v1/images/edits")
                self.assertEqual(body.count(b'name="image[]"'), 2)
                self.assertLess(body.index(b'filename="original.png"'), body.index(b'filename="reference.png"'))
                self.assertLess(body.index(original_bytes), body.index(reference_bytes))
            finally:
                server.shutdown()
                thread.join()

    def test_generated_group_output_count_can_be_frozen_per_task(self):
        pixel = io.BytesIO()
        Image.new("RGB", (8, 8)).save(pixel, "PNG")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source"
            source.mkdir()
            (source / "reference.png").write_bytes(pixel.getvalue())
            candidate = create_candidate_snapshot(source, [
                {"id": "shared-task", "path": "reference.png", "group_id": "shared-group",
                 "group_kind": "shared", "params": {"n": 4}},
                {"id": "text-task", "group_id": "text-group", "group_kind": "text",
                 "params": {"n": 5}},
            ], {"prompt": "fixture", "params": {"n": 2}}, root / "batch")

        self.assertEqual(
            [(row["group_kind"], row["params"]["n"]) for row in candidate["selected"]],
            [("shared", 4), ("text", 5)],
        )

    def test_old_pending_task_must_resume_original_run(self):
        pixel = io.BytesIO()
        Image.new("RGB", (8, 8)).save(pixel, "PNG")
        image = base64.b64encode(pixel.getvalue()).decode()
        posts = []

        class Handler(BaseHTTPRequestHandler):
            def reply(self, document):
                body = json.dumps(document).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.reply({"data": [{"id": "fixture"}]})

            def do_POST(self):
                posts.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.reply({"data": [{"b64_json": image}]})

            def log_message(self, *_):
                pass

        with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            root = Path(temp).resolve()
            source = root / "source"
            source.mkdir()
            (source / "original.png").write_bytes(pixel.getvalue())
            batch = root / "batch"
            candidate = create_candidate_snapshot(source, [
                {"id": "old", "path": "original.png", "prompt": "old-task-prompt", "group_kind": "shared"},
                {"id": "new", "path": "original.png", "prompt": "new-task-prompt"},
            ], {"prompt": "fixture"}, batch)
            gateway = Gateway(f"http://127.0.0.1:{server.server_port}/v1", "fixture")
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
            thread.start()
            try:
                scheduler = {"endpoint": gateway.endpoint, "user_limit": 1, "gateway_limit": 1}
                old = create_run_snapshot(batch, ["old"], "fixture", "default", scheduler)
                run = WorkbenchRun(batch, old["run_id"])
                run.init({"batch_dir": str(run.folder), "endpoint": gateway.endpoint, "concurrency": 1,
                          "requests": [_task(candidate, candidate["selected"][0], "fixture", "default")]})
                old_snapshot = (run.folder / "run.json").read_bytes()
                catalog = gateway.discover()
                stale = preview_run(batch, ["old"], gateway.endpoint, catalog, "fixture", "default", 1)
                with self.assertRaisesRegex(ValueError, "已经提交"):
                    execute_run(batch, stale, gateway)
                self.assertFalse(posts)
                fresh = preview_run(batch, ["new"], gateway.endpoint, catalog, "fixture", "default", 1)
                self.assertEqual(execute_run(batch, fresh, gateway)["counts"], {"done": 1})
                self.assertEqual(resume_run(batch, old["run_id"], gateway)["counts"], {"done": 1})
                self.assertEqual((run.folder / "run.json").read_bytes(), old_snapshot)
                # 模拟旧试用版已留下另一个可继续的运行，同一任务在其他运行已成功。
                overlap = create_run_snapshot(batch, ["new"], "fixture", "default", scheduler)
                overlap_run = WorkbenchRun(batch, overlap["run_id"])
                overlap_run.init({"batch_dir": str(overlap_run.folder), "endpoint": gateway.endpoint, "concurrency": 1,
                                  "requests": [_task(candidate, candidate["selected"][1], "fixture", "default")]})
                request = overlap_run.folder / "requests" / "new.json"
                pending_state = request.read_bytes()
                with self.assertRaisesRegex(ValueError, "其他运行已经派发"):
                    resume_run(batch, overlap["run_id"], gateway)
                self.assertEqual(request.read_bytes(), pending_state)
                self.assertEqual(len(posts), 2)
                self.assertIn(b"new-task-prompt", posts[0])
                self.assertIn(b"old-task-prompt", posts[1])
                self.assertEqual(posts[1].count(b'name="image[]"'), 1)
            finally:
                server.shutdown()
                thread.join()

    def test_routes_80_shared_and_80_text_without_sending_at_preview(self):
        pixel = io.BytesIO()
        Image.new("RGB", (8, 8)).save(pixel, "PNG")
        image = base64.b64encode(pixel.getvalue()).decode()
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.respond({"data": [{"id": "fixture", "capabilities": {
                    "operations": ["edit", "generate"], "n": [1, 2, 3, 4]}}]})

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                multipart = self.headers["Content-Type"].startswith("multipart/")
                n = int(re.search(rb'name="n"\r\n\r\n(\d+)', body)[1]) if multipart else json.loads(body)["n"]
                seen.append((self.path, n, body))
                self.respond({"data": [{"b64_json": image}] * n})

            def respond(self, value):
                content = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *_):
                pass

        with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            root = Path(temp).resolve()
            images = root / "images"
            images.mkdir()
            for name in ("input.png", "shared.png"):
                (images / name).write_bytes(pixel.getvalue())
            batch = root / "batches" / "fixture"
            candidate = create_candidate_snapshot(images, [
                {"id": "edit-1", "path": "input.png", "group_id": "edit-1", "group_kind": "edit"},
                *[{"id": f"shared-{i}", "path": "shared.png", "group_id": "shared", "group_kind": "shared"}
                  for i in range(80)],
                *[{"id": f"text-{i}", "group_id": "text", "group_kind": "text"} for i in range(80)],
                {"id": "shared-multi", "path": "shared.png", "group_id": "shared-multi",
                 "group_kind": "shared", "params": {"n": 3}},
                {"id": "text-multi", "group_id": "text-multi", "group_kind": "text",
                 "params": {"n": 4}, "prompt": "only this task"},
            ], {"name": "家具", "prompt": "默认提示词", "params": {"n": 2}}, batch)
            self.assertIsNone(candidate["selected"][-1]["path"])
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                gateway = Gateway(f"http://127.0.0.1:{server.server_port}/v1", "fixture")
                catalog = gateway.discover()
                ids = [task["id"] for task in candidate["selected"]]
                preview = preview_run(batch, ids, gateway.endpoint, catalog, "fixture", "default", 8,
                                      run_params={}, parameter_selection={}, inherit_fields=("n",))
                self.assertEqual([(row["kind"], row["request_count"], row["expected_images"]) for row in preview["groups"]],
                                 [("edit", 1, 2), ("shared", 80, 80), ("text", 80, 80),
                                  ("shared", 1, 3), ("text", 1, 4)])
                self.assertFalse(seen)
                self.assertFalse((batch / "runs").exists())
                result = execute_run(batch, preview, gateway)
                self.assertEqual(result["counts"], {"done": 163})
                self.assertEqual(Counter((path, n) for path, n, _ in seen),
                                 {("/v1/images/edits", 2): 1, ("/v1/images/edits", 1): 80,
                                  ("/v1/images/edits", 3): 1, ("/v1/images/generations", 1): 80,
                                  ("/v1/images/generations", 4): 1})
                self.assertEqual(sum(b"only this task" in body for _, _, body in seen), 1)
                from batch_image.workbench import first_batch_send, list_batch_choices
                self.assertIsNotNone(first_batch_send(batch))
                self.assertEqual(list_batch_choices(root)[0][2], f"家具 · {candidate['created_local']}")
                with self.assertRaisesRegex(ValueError, "已经提交"):
                    execute_run(batch, preview, gateway)
                self.assertEqual(len(seen), 163)
            finally:
                server.shutdown()
                thread.join()
