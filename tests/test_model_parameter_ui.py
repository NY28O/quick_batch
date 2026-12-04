import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Thread
import time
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
        from PySide6.QtWidgets import QPushButton

        self.assertFalse(any("试跑" in button.text() for button in self.page.page.findChildren(QPushButton)))

    def test_parameter_rejection_shows_both_actions_in_task_row(self):
        from workbench_submit import DETAIL

        self._ready_submit()
        self.page.show_row({"id": "3-5", "state": "failed", "http_status": 400,
                            "reason": "parameter_rejected"})
        row = self.page.rows["3-5"]
        self.page.show_task_detail(row, DETAIL)
        text = self.page.tasks.cellWidget(row + 1, 0).toPlainText()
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
        self.assertIn("2048 × 1152", self.page.parameter_button.text())
        self.assertIn("2048×1152", self.page.parameter_panel.notes["resolution"].text())
        self.page.preview(False)
        self.assertIn("size=2048x1152", self.page.details.toPlainText())
        self.assertIn("未验证", self.page.details.toPlainText())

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

    def test_submit_uses_frozen_group_counts_by_default(self):
        from batch_image.capabilities import Catalog, Gateway
        from batch_image.workbench import create_candidate_snapshot

        batch = self.window.workspace / "batches" / "text"
        candidate = create_candidate_snapshot(None, [
            {"id": "first", "group_kind": "text", "group_id": "first-group", "params": {"n": 2}},
            {"id": "second", "group_kind": "text", "group_id": "second-group", "params": {"n": 3}},
        ], {"prompt": "测试"}, batch)
        model = "fixture"
        self.page.catalog = Catalog({model: {"id": model, "capabilities": {
            "operations": ["generate"], "n": [2, 3]}}})
        self.page.gateway = Gateway("http://localhost:1/v1", "test-key")
        self.page.model.addItem(model)
        self.page.batch.addItem("文生图", (batch, candidate))
        self.assertEqual(self.page.estimated_images(self.page.selected_ids()), 5)
        self.page.preview(False)
        details = self.page.details.toPlainText()
        self.assertIn("first · 实际发送参数：n=2", details)
        self.assertIn("second · 实际发送参数：n=3", details)

    def test_confirmation_displays_provider_specific_wire_fields(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QFrame, QPlainTextEdit, QPushButton

        buttons = self._ready_submit(model="minimax-h3-image", capabilities={
            "operations": ["edit"], "image_size": ["2720x1536"], "aspect_ratio": ["16:9"],
            "num_images": [2]})
        buttons["resolution", "2K"].click()
        buttons["ratio", "16:9"].click()
        buttons["n", 2].click()
        seen = {}

        def inspect_and_close():
            preview = self.page.page.findChild(QFrame, "sendPreview")
            try:
                if preview is None:
                    return
                seen["side_by_side"] = (preview.isVisible() and self.page.tasks.isVisible()
                                        and preview.mapTo(self.window, preview.rect().topLeft()).x()
                                        > self.page.tasks.mapTo(self.window, self.page.tasks.rect().topLeft()).x())
                buttons = {button.text(): button for button in preview.findChildren(QPushButton)}
                seen["can_send"] = buttons["确认发送"].isEnabled()
                buttons["查看参数明细"].click()
                details = preview.findChild(QPlainTextEdit)
                if details.isVisible():
                    seen["details"] = details.toPlainText()
            finally:
                if preview:
                    next(button for button in preview.findChildren(QPushButton)
                         if button.text() == "返回检查").click()
                elif modal := self.app.activeModalWidget():
                    modal.reject()

        self.window.resize(1440, 758)
        self.window.set_page("submit")
        self.window.show()
        with patch("workbench_submit.execute_run") as execute:
            QTimer.singleShot(0, inspect_and_close)
            self.page.preview(True)
            execute.assert_not_called()
        self.assertTrue(seen.get("can_send"), self.page.status.text())
        self.assertTrue(seen.get("side_by_side"))
        text = seen.get("details", "")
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

        buttons = self._ready_submit(model="gpt-image-2.6-flare-tokenhub")
        self.window.resize(840, 600)
        self.window.set_page("submit")
        self.window.show()
        self.app.processEvents()
        self.assertTrue(self.page.send.isVisible())
        self.assertTrue(self.window.rect().contains(self.page.send.mapTo(self.window, QPoint(0, 0))))
        self.page.parameter_button.click()
        self.app.processEvents()
        popup = self.page.parameter_popup
        self.assertTrue(popup.isVisible())
        self.page.advanced_parameters.click()
        self.app.processEvents()
        button = buttons["ratio", "16:9"]
        self.assertGreaterEqual(button.height(), button.minimumSizeHint().height())
        last_button = buttons["output_format", "webp"]
        self.assertLessEqual(last_button.mapTo(popup, QPoint(last_button.width(), 0)).x(), popup.width())
        buttons["resolution", "2K"].click()
        button.click()
        popup.hide()
        self.page.preview(False)
        self.assertIn("size=2048x1152", self.page.details.toPlainText())

    def test_compact_window_keeps_send_confirmation_in_the_visible_footer(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QPushButton

        self._ready_submit()
        self.window.resize(840, 600)
        self.window.set_page("submit")
        self.window.show()
        self.app.processEvents()
        seen = {}

        def choose():
            buttons = self.page.page.findChildren(QPushButton)
            seen["visible"] = any(button.text() == "确认发送" and button.isVisible() and button.isEnabled()
                                  and self.window.rect().contains(button.mapTo(self.window, button.rect().bottomRight()))
                                  for button in buttons)
            next(button for button in self.page.send_preview.findChildren(QPushButton)
                 if button.text() == "返回检查").click()

        QTimer.singleShot(0, choose)
        self.page.send.click()
        self.assertTrue(seen.get("visible"))

    def test_route_change_requires_fresh_preview_and_preview_never_sends(self):
        from PIL import Image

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
                content = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def do_GET(self):
                calls.append(("GET", self.path))
                self.respond({"data": [{"id": model}], "route_config_identity": route[0]})

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                calls.append(("POST", body))
                self.respond({"model": "actual-image-model", "data": [{"b64_json": encoded}]})

        def wait():
            deadline = time.monotonic() + 12
            while self.window._jobs and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.assertFalse(self.window._jobs, f"等待网关操作超时：{self.page.status.text()}")

        buttons = self._ready_submit(model=model)
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            worker.start()
            try:
                self.page.endpoint.setText(f"http://127.0.0.1:{server.server_port}/v1")
                self.page.key.setText("test-key")
                self.page.discover()
                wait()
                self.assertEqual(self.page.model_list_state.text(), "模型列表已更新")
                buttons["quality", "high"].click()
                self.page.preview(False)
                self.assertIn("未验证", self.page.details.toPlainText())
                self.assertFalse(any(method == "POST" for method, _ in calls))

                # 预览使用已读取的 provider-a；网关在确认前改用 provider-b，禁止发送旧预览。
                route[0] = "provider-b"
                with patch.object(self.page, "confirm_send", return_value=True):
                    self.page.preview(True)
                    wait()
                self.assertIn("网关能力或提交设置已变更", self.page.status.text())
                self.assertFalse(any(method == "POST" for method, _ in calls))
                self.page.discover()
                wait()
                with patch.object(self.page, "confirm_send", return_value=True):
                    self.page.preview(True)
                    wait()
                post = [body for method, body in calls if method == "POST"]
                self.assertEqual(len(post), 1)
                self.assertIn(b'name="quality"\r\n\r\nhigh\r\n', post[0])
            finally:
                server.shutdown()
                worker.join()
