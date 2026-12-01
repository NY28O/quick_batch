import os
from pathlib import Path
import sys
import tempfile
import unittest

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
