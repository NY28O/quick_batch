import json
from pathlib import Path
import sys
import tempfile
from threading import Event
import unittest

from tests.test_batch import ok, server

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))

from batch_image import runner
from batch_image.provider import Response


ERROR_CODE = "tokenhub_image_background_unsupported"


class ParameterHaltTests(unittest.TestCase):
    def test_known_rejection_preserves_safe_details_without_gateway_message(self):
        key = "local-test-key"
        response = Response(400, json.dumps({"error": {"code": ERROR_CODE, "message": key}}).encode(),
                            "request-42", None)
        task = {"operation": "edit", "params": {"model": "flare", "background": "transparent"}}
        state, details, _ = runner.process_response(None, task, response, key)
        self.assertEqual(state, "failed")
        self.assertEqual(details["http_status"], 400)
        self.assertEqual(details["provider_request_id"], "request-42")
        self.assertEqual(details["reason"], "parameter_rejected")
        self.assertEqual(details["error_code"], ERROR_CODE)
        self.assertEqual(details["error_message"], "当前路由不接受透明背景参数")
        self.assertEqual(details["action_options"], ["use_gateway_default", "change_model"])
        self.assertEqual(details["halt_scope"], "same_config")
        self.assertNotIn(key, str(details))

    def test_similar_or_oversized_error_keeps_generic_rejection(self):
        for payload in ({"error": {"code": "invalid_request", "message": ERROR_CODE}},
                        {"error": {"code": [ERROR_CODE]}},
                        {"error": {"code": ERROR_CODE, "message": "x" * (64 * 1024)}}):
            with self.subTest(code=payload["error"]["code"]):
                response = Response(400, json.dumps(payload).encode(), None, None)
                state, details, halt = runner.process_response(None, {}, response, "local")
                self.assertEqual((state, details["reason"], halt), ("failed", "request_rejected", None))

    def test_same_configuration_stays_pending_in_both_schedulers_and_on_resume(self):
        for adaptive in (False, True):
            with self.subTest(adaptive=adaptive), tempfile.TemporaryDirectory() as directory:
                batch = runner.Batch(Path(directory) / "run")
                sent = []
                second_started = Event()
                release_second = Event()

                def respond(path, body, headers):
                    prompt = json.loads(body)["prompt"]
                    sent.append(prompt)
                    if prompt == "reject":
                        if not second_started.wait(5):
                            return 503, {}, {}
                        return 400, {"error": {"code": ERROR_CODE}}, {}
                    if prompt == "in-flight":
                        second_started.set()
                        if not release_second.wait(5):
                            return 503, {}, {}
                    if prompt == "changed":
                        release_second.set()
                    return ok(1)

                def task(name, **changes):
                    return {"id": name, "operation": "generate", "files": [],
                            "params": {"model": "flare", "prompt": name,
                                       "background": "transparent", "quality": "low", **changes}}

                with server(respond) as endpoint:
                    plan = {"endpoint": endpoint, "batch_dir": str(batch.folder), "concurrency": 2,
                            "requests": [task("reject"), task("in-flight"), task("same"),
                                         task("changed", quality="high"), task("other", model="other")]}
                    batch.init(plan)
                    result = runner.schedule(batch, plan, "local", adaptive=adaptive)
                    self.assertEqual(result["counts"], {"failed": 1, "done": 3, "pending": 1})
                    rows = {row["id"]: row for row in result["requests"]}
                    self.assertEqual(rows["reject"]["reason"], "parameter_rejected")
                    self.assertEqual(rows["same"]["state"], "pending")
                    if adaptive:
                        self.assertEqual(result["scheduler"]["reason"], "parameter_rejected")
                    self.assertCountEqual(sent, ["reject", "in-flight", "changed", "other"])

                    reopened = runner.Batch(batch.folder)
                    resumed = runner.schedule(reopened, reopened.load(), "local", adaptive=adaptive)
                    self.assertEqual(resumed["counts"], result["counts"])
                    self.assertCountEqual(sent, ["reject", "in-flight", "changed", "other"])


if __name__ == "__main__":
    unittest.main()
