import base64
from email.parser import BytesParser
from email.policy import default
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))

from batch_image.capabilities import Gateway
from batch_image.submission import execute_run, preview_run, probe_task, resume_run, WorkbenchRun
from batch_image.workbench import create_candidate_snapshot


class WireSubmissionTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        root = Path(temp).resolve()
        source = root / "source"
        source.mkdir()
        self.batch = root / "batch"
        png = io.BytesIO()
        Image.new("RGBA", (2, 2), (4, 8, 12, 128)).save(png, "PNG")
        image = png.getvalue()
        for name in ("3-5", "3-6"):
            (source / f"{name}.png").write_bytes(image)
        create_candidate_snapshot(source, [{"id": k, "path": f"{k}.png"} for k in ("3-5", "3-6")],
                                  {"prompt": "测试", "params": {"size": "1024x1024", "n": 2,
                                                               "background": "transparent"}}, self.batch)
        self.posts = []
        self.model = "gpt-image-2.6-flare-tokenhub"
        self.route = "route-a"
        self.capabilities = {}
        self.opaque = False
        owner = self
        encoded = base64.b64encode(image).decode("ascii")
        opaque = io.BytesIO()
        Image.new("RGB", (2, 2), (4, 8, 12)).save(opaque, "PNG")
        opaque_encoded = base64.b64encode(opaque.getvalue()).decode("ascii")

        class GatewayHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, payload):
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.respond({"data": [{"id": owner.model, "capabilities": owner.capabilities}],
                              "route_config_identity": owner.route})

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                message = BytesParser(policy=default).parsebytes(
                    b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body)
                fields = {part.get_param("name", header="content-disposition"):
                          part.get_payload(decode=True).decode("utf-8")
                          for part in message.iter_parts() if part.get_filename() is None}
                owner.posts.append((self.path, fields))
                n = int(fields.get("n", fields.get("num_images", "1")))
                self.respond({"model": owner.model, "actual_model": "actual-fixture",
                              "data": [{"b64_json": opaque_encoded if owner.opaque else encoded}] * n})

        server = ThreadingHTTPServer(("127.0.0.1", 0), GatewayHandler)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.gateway = Gateway(f"http://127.0.0.1:{server.server_port}/v1", "test")

    def preview(self, selection, *, ids=None, background="default"):
        return preview_run(self.batch, ids or ["3-5"], self.gateway.endpoint, self.gateway.discover(),
                           self.model, background, 2, run_params={}, parameter_selection=selection,
                           require_pilot=True)

    def test_probe_and_batch_send_identical_converted_multipart_settings(self):
        selection = {"resolution": "2K", "ratio": "16:9"}
        preview = self.preview(selection, ids=["3-5", "3-6"])
        self.assertEqual(preview["wire_parameters"], [{"size": "2048x1152"}])
        self.assertEqual(self.posts, [])
        self.assertTrue(preview["probe_required_ids"])
        with self.assertRaisesRegex(ValueError, "试跑"):
            execute_run(self.batch, preview, self.gateway)
        probe_task(self.batch, "3-5", self.gateway, self.gateway.discover(), self.model,
                   "default", run_params={}, parameter_selection=selection)
        preview = self.preview(selection, ids=["3-5", "3-6"])
        self.assertEqual(preview["actual_models"], {"3-5": "actual-fixture"})
        self.assertFalse(preview["probe_required_ids"])
        result = execute_run(self.batch, preview, self.gateway)
        self.assertEqual(result["counts"], {"done": 2})
        self.assertEqual(self.posts, [("/v1/images/edits",
                                      {"model": self.model, "prompt": "测试", "size": "2048x1152"})] * 3)
        frozen = WorkbenchRun(self.batch, result["run_id"]).load()
        self.assertEqual(frozen["requests"][0]["params"]["size"], "2048x1152")
        self.route = "route-b"
        self.assertTrue(self.preview(selection)["probe_required_ids"])

    def test_edit_route_without_count_field_can_inherit_one_image(self):
        self.model = "mai-image-2.7"
        source = self.batch.parent / "source"
        batch = self.batch.with_name("single-edit")
        create_candidate_snapshot(source, [
            {"id": "one", "path": "3-5.png", "group_kind": "edit", "params": {"n": 1}},
            {"id": "two", "path": "3-6.png", "group_kind": "edit", "params": {"n": 2}},
        ], {"prompt": "测试"}, batch)
        catalog = self.gateway.discover()
        for task, conflicts, wire in (("one", [], {}), ("two", ["n"], {})):
            with self.subTest(task=task):
                preview = preview_run(batch, [task], self.gateway.endpoint, catalog, self.model, "default", 1,
                                      run_params={}, parameter_selection={}, inherit_fields=("n",))
                self.assertEqual([row["field"] for row in preview["conflicts"]], conflicts)
                self.assertEqual(preview["wire_by_id"][task], wire)

    def test_minimax_uses_gateway_declared_provider_fields(self):
        self.model = "minimax-h3-image"
        self.capabilities = {"operations": ["edit"], "area": ["1K", "2K", "4K"],
                             "aspect_ratio": ["16:9"], "n": {"min": 1, "max": 9}}
        selection = {"resolution": "2K", "ratio": "16:9", "n": 2}
        preview = self.preview(selection)
        self.assertEqual(preview["wire_parameters"], [{"area": "2K", "aspect_ratio": "16:9", "n": 2}])
        self.assertEqual(preview["expected_images"], 2)
        result = execute_run(self.batch, preview, self.gateway)
        self.assertEqual(result["counts"], {"done": 1})
        self.assertEqual(self.posts, [("/v1/images/edits",
                                      {"model": self.model, "prompt": "测试", "area": "2K",
                                       "aspect_ratio": "16:9", "n": "2"})])

    def test_resume_sends_frozen_provider_fields_and_checks_return_count(self):
        self.model = "minimax-h3-image"
        self.capabilities = {"operations": ["edit"], "image_size": ["2048x2048"],
                             "aspect_ratio": ["1:1"], "num_images": [2]}
        selection = {"resolution": "2K", "ratio": "1:1", "n": 2}
        preview = preview_run(self.batch, ["3-5"], self.gateway.endpoint, self.gateway.discover(),
                              self.model, "default", 1, parameter_selection=selection, require_pilot=True)
        self.assertEqual(preview["wire_parameters"],
                         [{"image_size": "2048x2048", "aspect_ratio": "1:1", "num_images": 2}])
        # Pause when execution signals that scheduling started. The fixed wire settings must
        # survive serialization and be used on resume, with no standard size/count duplicated.
        stop = Event()
        from unittest.mock import patch
        from batch_image import submission
        original_schedule = submission._schedule

        def pause_before_dispatch(*args, **kwargs):
            stop.set()
            return original_schedule(*args, **kwargs)

        with patch.object(submission, "_schedule", side_effect=pause_before_dispatch):
            run = execute_run(self.batch, preview, self.gateway, stop_event=stop)
        self.assertEqual(self.posts, [])
        self.route = "route-b"
        with self.assertRaisesRegex(ValueError, "路由"):
            resume_run(self.batch, run["run_id"], self.gateway)
        self.assertEqual(self.posts, [])
        self.route = "route-a"
        resumed = resume_run(self.batch, run["run_id"], self.gateway)
        self.assertEqual(resumed["counts"], {"done": 1})
        self.assertEqual(self.posts[0][1], {"model": self.model, "prompt": "测试",
                                           "image_size": "2048x2048", "aspect_ratio": "1:1", "num_images": "2"})
        self.assertEqual(len(list((self.batch / "runs" / run["run_id"] / "raw" / "3-5").glob("*.png"))), 2)

    def test_opaque_return_cannot_verify_an_explicit_transparent_setting(self):
        self.model = "gpt-image-2.6-sunburst-tokenhub"
        self.opaque = True
        selection = {"background": "transparent"}
        record = probe_task(self.batch, "3-5", self.gateway, self.gateway.discover(), self.model,
                            "transparent", run_params={}, parameter_selection=selection)
        self.assertEqual(record["outcome"], "opaque")
        preview = self.preview(selection, background="transparent")
        self.assertEqual(preview["probe_required_ids"], ["3-5"])
        with self.assertRaisesRegex(ValueError, "试跑"):
            execute_run(self.batch, preview, self.gateway)
        self.assertEqual(len(self.posts), 1)

    def test_rejected_transparency_is_never_silently_removed_and_sent(self):
        preview = self.preview({"background": "transparent"}, background="transparent")
        self.assertTrue(preview["conflicts"])
        with self.assertRaisesRegex(ValueError, "冲突"):
            execute_run(self.batch, preview, self.gateway)
        self.assertEqual(self.posts, [])
        result = execute_run(self.batch, self.preview({}), self.gateway)
        self.assertEqual(result["counts"], {"done": 1})
        self.assertNotIn("background", self.posts[0][1])

    def test_route_change_between_confirmation_and_send_does_not_post(self):
        self.capabilities = {"size": ["2048x1152"]}
        preview = self.preview({"resolution": "2K", "ratio": "16:9"})
        self.assertFalse(preview["probe_required_ids"])
        self.route = "route-b"
        with self.assertRaisesRegex(ValueError, "变更"):
            execute_run(self.batch, preview, self.gateway)
        self.assertEqual(self.posts, [])


if __name__ == "__main__":
    unittest.main()
