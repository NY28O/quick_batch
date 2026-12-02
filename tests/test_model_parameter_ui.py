import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))

try:
    from PySide6.QtWidgets import QApplication
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, "请安装桌面依赖")
class ModelParameterUiTests(unittest.TestCase):
    def setUp(self):
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        self.app = QApplication.instance() or QApplication([])
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.window = WorkbenchWindow(Path(temporary.name), page_factories={"submit": build_submit}, smoke=True)
        self.addCleanup(self.window.close)
        self.page = self.window.pages["submit"].submit

    def test_flare_alias_shows_disabled_transparency_with_reason(self):
        from batch_image.capabilities import Catalog

        model = "gpt-image-2.6-flare-tokenhub"
        self.page.catalog = Catalog({model: {"id": model}})
        self.page.model.addItem(model)
        button = self.page.parameter_panel.buttons["background", "transparent"]
        self.assertFalse(button.isEnabled())
        self.assertIn("当前路由", self.page.parameter_panel.notes["background"].text())

    def test_groups_and_statuses_remain_separate(self):
        self.assertEqual(list(self.page.parameter_panel.notes),
                         ["resolution", "ratio", "quality", "n", "background", "output_format"])
        self.page.model_list_state.setText("模型列表已更新")
        self.page.invalidate_check()
        self.assertEqual(self.page.model_list_state.text(), "模型列表已更新")
        self.assertIn("未检查", self.page.local_check_state.text())
        self.assertIn("未试跑", self.page.pilot_state.text())

    def test_parameter_rejection_shows_both_actions_in_task_row(self):
        self.page.tasks.insertRow(0)
        self.page.rows["3-5"] = 0
        self.page.show_row({"id": "3-5", "state": "failed", "http_status": 400,
                            "reason": "parameter_rejected"})
        text = self.page.tasks.item(0, 4).text()
        for expected in ("当前路由不接受透明背景参数", "改用网关默认", "更换模型"):
            self.assertIn(expected, text)

    def _ready_submit(self, *, model="gpt-image-2.6-flare", capabilities=None, frozen=None):
        from PIL import Image
        from batch_image.capabilities import Catalog, Gateway
        from batch_image.workbench import create_candidate_snapshot

        source = self.window.workspace / "source"
        source.mkdir()
        Image.new("RGB", (4, 4)).save(source / "3-5.png")
        batch = self.window.workspace / "batches" / "3-5"
        candidate = create_candidate_snapshot(
            source, [{"id": "3-5", "path": "3-5.png"}],
            {"prompt": "测试", "params": frozen or {}}, batch)
        self.page.catalog = Catalog({model: {"id": model, "capabilities": capabilities or {}}})
        self.page.gateway = Gateway("http://localhost:1/v1", "test-key")
        self.page.model.addItem(model)
        self.page.batch.addItem("3-5", (batch, candidate))
        return self.page.parameter_panel.buttons

    def test_size_buttons_check_actual_pixels_when_gateway_omits_size_options(self):
        buttons = self._ready_submit()
        buttons["resolution", "2K"].click()
        buttons["ratio", "16:9"].click()
        self.assertIn("2048×1152", self.page.parameter_panel.notes["resolution"].text())
        self.page.preview(False)
        self.assertIn("size=2048x1152", self.page.details.toPlainText())
        self.assertIn("待试跑", self.page.pilot_state.text())

    def test_default_can_be_selected_again_and_omits_the_wire_field(self):
        buttons = self._ready_submit(capabilities={"operations": ["edit"], "background": ["opaque"]})
        buttons["background", "opaque"].click()
        self.page.preview(False)
        self.assertIn("background=opaque", self.page.details.toPlainText())
        buttons["background", "default"].click()
        self.assertIn("未检查", self.page.local_check_state.text())
        self.assertTrue(buttons["background", "default"].isChecked())
        self.assertFalse(buttons["background", "opaque"].isChecked())
        self.page.preview(False)
        self.assertIn("background：网关默认（不发送）", self.page.details.toPlainText())

    def test_freeze_is_only_applied_after_explicit_selection(self):
        buttons = self._ready_submit(frozen={"quality": "low", "background": "transparent"})
        self.page.preview(False)
        self.assertNotIn("quality=low", self.page.details.toPlainText())
        self.assertNotIn("background=transparent", self.page.details.toPlainText())
        quality = self.page.parameters["quality"]
        quality.setCurrentIndex(quality.findText("沿用冻结参数"))
        self.page.preview(False)
        self.assertIn("quality=low", self.page.details.toPlainText())
        self.assertNotIn("background=transparent", self.page.details.toPlainText())
        buttons["quality", "default"].click()
        self.page.preview(False)
        self.assertNotIn("quality=low", self.page.details.toPlainText())

    def test_confirmation_displays_provider_specific_wire_fields(self):
        from PySide6.QtWidgets import QMessageBox

        buttons = self._ready_submit(model="minimax-h3-image", capabilities={
            "operations": ["edit"], "image_size": ["2720x1536"], "aspect_ratio": ["16:9"],
            "num_images": [2]})
        buttons["resolution", "2K"].click()
        buttons["ratio", "16:9"].click()
        buttons["n", 2].click()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as question:
            self.page.preview(True)
        self.assertTrue(question.called, self.page.status.text())
        text = question.call_args.args[2]
        self.assertIn("image_size=2720x1536", text)
        self.assertIn("aspect_ratio=16:9", text)
        self.assertIn("num_images=2", text)
        self.assertIn("background：网关默认（不发送）", text)

    def test_exposes_additional_ratios_and_submits_the_selected_value(self):
        buttons = self._ready_submit()
        panel = self.page.parameter_panel
        self.assertFalse(buttons["ratio", "4:3"].isVisibleTo(panel))
        panel.expanders["ratio"].click()
        self.assertTrue(buttons["ratio", "4:3"].isVisibleTo(panel))
        buttons["ratio", "4:3"].click()
        self.page.preview(False)
        self.assertIn("size=1024x768", self.page.details.toPlainText())

    def test_compact_window_leaves_parameter_buttons_clickable(self):
        from PySide6.QtCore import QPoint
        from PySide6.QtWidgets import QScrollArea

        buttons = self._ready_submit(model="gpt-image-2.6-flare-tokenhub")
        self.window.resize(840, 600)
        self.window.set_page("submit")
        self.window.show()
        self.app.processEvents()
        button = buttons["ratio", "16:9"]
        self.assertGreaterEqual(button.height(), button.minimumSizeHint().height())
        viewport = self.page.page.findChild(QScrollArea).viewport()
        last_button = buttons["output_format", "webp"]
        self.assertLessEqual(last_button.mapTo(viewport, QPoint(last_button.width(), 0)).x(), viewport.width())
        buttons["resolution", "2K"].click()
        button.click()
        self.page.preview(False)
        self.assertIn("size=2048x1152", self.page.details.toPlainText())

    def test_probe_displays_reported_model_and_route_change_invalidates_it(self):
        from PIL import Image
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QMessageBox

        model = "gpt-image-2.6-sunburst-tokenhub"
        route = ["provider-a"]
        calls = []
        png = io.BytesIO()
        Image.new("RGBA", (3, 3), (5, 20, 50, 0)).save(png, format="PNG")
        encoded = base64.b64encode(png.getvalue()).decode()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def respond(self, body):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_GET(self):
                calls.append(("GET", self.path))
                self.respond({"data": [{"id": model}], "route_config_identity": route[0]})

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                calls.append(("POST", body))
                self.respond({"model": "actual-image-model", "data": [{"b64_json": encoded}]})

        def wait():
            for _ in range(300):
                if not self.window._jobs:
                    return
                QTest.qWait(10)
            self.fail("等待网关操作超时")

        buttons = self._ready_submit(model=model)
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                self.page.endpoint.setText(f"http://127.0.0.1:{server.server_port}/v1")
                self.page.key.setText("test-key")
                self.page.discover()
                wait()
                self.assertEqual(self.page.model_list_state.text(), "模型列表已更新")
                self.assertIn("未试跑", self.page.pilot_state.text())
                buttons["quality", "high"].click()
                self.page.preview(False)
                self.assertIn("待试跑", self.page.pilot_state.text())
                self.assertFalse(any(method == "POST" for method, _ in calls))
                self.page.tasks.selectRow(0)
                with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                    self.page.probe_selected()
                    wait()
                post = [body for method, body in calls if method == "POST"]
                self.assertEqual(len(post), 1)
                self.assertIn(b'name="quality"\r\n\r\nhigh\r\n', post[0])
                self.assertIn("当前设置已试跑", self.page.pilot_state.text())
                self.assertIn("上次试跑实际使用的模型", self.page.status.text())
                self.assertIn("actual-image-model", self.page.status.text())
                self.assertIn("下次实际路由可能不同", self.page.status.text())
                route[0] = "provider-b"
                self.page.discover()
                wait()
                self.page.preview(False)
                self.assertIn("待试跑", self.page.pilot_state.text())
                self.assertNotIn("actual-image-model", self.page.details.toPlainText())
                self.assertEqual([method for method, _ in calls].count("POST"), 1)
            finally:
                server.shutdown()
                worker.join()
