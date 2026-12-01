import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "batch-image" / "scripts"))

from batch_image.catalog_workspace import (
    discover_source_images, filter_source_images, list_presets, make_thumbnail, save_preset,
)
from batch_image.workbench import load_candidate_snapshot

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
except ImportError:
    QApplication = None


class PrepareFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.source = self.root / "图库"
        self.source.mkdir()
        for name in ("7-01.png", "7-02.png", "10-1.png", "花瓶.png"):
            Image.new("RGBA", (91, 63), (40, 50, 160, 140)).save(self.source / name)


class PrepareCatalogTest(PrepareFixture):
    def test_flat_mixed_library_filter_and_thumbnail(self):
        nested = self.source / "nested"
        nested.mkdir()
        Image.new("RGB", (4, 4)).save(nested / "7-03.png")
        (self.source / "ignore.txt").write_text("fixture")
        images = discover_source_images(self.source)
        self.assertEqual([item.filename for item in images], ["7-01.png", "7-02.png", "10-1.png", "花瓶.png"])
        self.assertEqual([item.group for item in images], [7, 7, 10, None])
        self.assertEqual(len({item.task_id.lower() for item in images}), 4)
        self.assertEqual([item.filename for item in filter_source_images(images, "02", 7)], ["7-02.png"])
        self.assertEqual([item.filename for item in filter_source_images(images, "花瓶")], ["花瓶.png"])
        self.assertTrue(make_thumbnail(self.source, images[-1]).startswith(b"\x89PNG"))

    def test_save_edit_and_copy_preset_and_exclude_run_parameters(self):
        self.assertEqual([row["name"] for row in list_presets(self.workspace)], ["温暖家居"])
        self.assertFalse(self.workspace.exists())
        preset = {"name": "家具", "prompt": "原提示词", "params": {
            "n": 2, "size": "auto", "model": "ignored", "background": "transparent", "concurrency": 4},
        }
        self.assertEqual(save_preset(self.workspace, preset)["params"], {"n": 2, "size": "auto"})
        with self.assertRaises(ValueError):
            save_preset(self.workspace, preset)
        save_preset(self.workspace, {**preset, "name": "家具副本"})
        save_preset(self.workspace, {**preset, "prompt": "更新内容"}, replace=True)
        self.assertEqual({row["name"]: row["prompt"] for row in list_presets(self.workspace)
                          if row["name"] != "温暖家居"},
                         {"家具": "更新内容", "家具副本": "原提示词"})

    def test_warm_home_is_editable_without_changing_other_workspaces(self):
        preset, = list_presets(self.workspace)
        self.assertEqual(preset["name"], "温暖家居")
        self.assertIn("水彩绘本", preset["prompt"])
        self.assertIn("alpha=0", preset["prompt"])
        self.assertIn("本款配色", preset["image_prompt"])
        self.assertIn("内部设计", preset["image_prompt"])
        self.assertNotIn("{", preset["prompt"] + preset["image_prompt"])
        self.assertFalse(self.workspace.exists())
        with self.assertRaises(ValueError):
            save_preset(self.workspace, preset)
        revised = {**preset, "image_prompt": "本款配色：浅栗色。"}
        self.assertEqual(save_preset(self.workspace, revised, replace=True), revised)
        self.assertEqual(list_presets(self.workspace), [revised])
        self.assertEqual(list_presets(self.root / "other"), [preset])


@unittest.skipIf(QApplication is None, "请安装桌面依赖")
class PreparePageTest(PrepareFixture):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def close_window(self, window):
        window.close()
        self.assertTrue(window.pool.waitForDone(5000))
        self.app.processEvents()

    def test_folder_filter_checked_rows_and_edit_prompt_freeze_offline(self):
        from PySide6.QtTest import QSignalSpy
        from workbench_prepare import PreparePanel, build_prepare
        from workbench_ui import WorkbenchWindow

        window = WorkbenchWindow(self.workspace, page_factories={"prepare": build_prepare})
        self.addCleanup(self.close_window, window)
        panel = window.pages["prepare"].findChild(PreparePanel)
        with patch.object(socket, "getaddrinfo", side_effect=AssertionError("冻结不得联网")), \
                patch("workbench_prepare.QFileDialog.getExistingDirectory", return_value=str(self.source)):
            panel.open_library.click()
            self.wait_until(lambda: panel.images.count() == 4)
            panel.filename_filter.setText("7-01")
            panel.images.item(0).setCheckState(Qt.CheckState.Checked)
            panel.filename_filter.setText("花瓶")
            panel.images.item(0).setCheckState(Qt.CheckState.Checked)
            panel.images.setCurrentRow(0)
            panel.prompt.setPlainText("批量提示词")
            panel.override.setPlainText("花瓶的逐图提示词")
            self.assertEqual(panel.final_prompt.toPlainText(), "花瓶的逐图提示词")
            self.assertFalse(self.workspace.exists())
            spy = QSignalSpy(panel.batch_frozen)
            panel.freeze.click()
            self.wait_until(lambda: spy.count() == 1)
        batch_dir = spy.at(0)[0]
        self.assertEqual(batch_dir.parent, self.workspace / "batches")
        candidate = load_candidate_snapshot(batch_dir)
        self.assertEqual([(row["path"], row["prompt"]) for row in candidate["selected"]],
                         [("7-01.png", "批量提示词"), ("花瓶.png", "花瓶的逐图提示词")])

    def test_applies_preset_and_saves_copy_then_updates_original(self):
        from PySide6.QtWidgets import QLabel
        from workbench_prepare import PreparePanel, build_prepare
        from workbench_ui import WorkbenchWindow

        save_preset(self.workspace, {"name": "原预设", "prompt": "初始提示词", "params": {
            "quality": "custom", "n": 3,
        }})
        window = WorkbenchWindow(self.workspace, page_factories={"prepare": build_prepare})
        self.addCleanup(self.close_window, window)
        window.show()
        panel = window.pages["prepare"].findChild(PreparePanel)
        self.wait_until(lambda: panel.presets.findText("原预设") >= 0)
        panel.presets.setCurrentIndex(panel.presets.findText("原预设"))
        self.assertEqual(panel.prompt.toPlainText(), "初始提示词")
        labels = {label.text() for label in panel.findChildren(QLabel)}
        self.assertTrue(labels.isdisjoint({"输出尺寸", "输出质量", "输出格式", "每图输出数"}))
        panel.prompt.setPlainText("副本提示词")
        with patch("workbench_prepare.QInputDialog.getText", return_value=("副本", True)):
            panel.save_as.click()
            self.wait_until(lambda: panel.presets.findText("副本") >= 0)
        panel.presets.setCurrentIndex(panel.presets.findText("原预设"))
        panel.prompt.setPlainText("更新提示词")
        panel.save.click()
        self.wait_until(lambda: panel.status.text() == "已保存预设：原预设")
        self.assertEqual({row["name"]: row["prompt"] for row in list_presets(self.workspace)
                          if row["name"] != "温暖家居"},
                         {"原预设": "更新提示词", "副本": "副本提示词"})
        self.assertEqual(next(row["params"] for row in list_presets(self.workspace) if row["name"] == "原预设"),
                         {"quality": "custom", "n": 3})

    def test_warm_home_freezes_generated_defaults_and_manual_per_image_override(self):
        from PySide6.QtTest import QSignalSpy
        from workbench_prepare import PreparePanel, build_prepare
        from workbench_ui import WorkbenchWindow

        window = WorkbenchWindow(self.workspace, page_factories={"prepare": build_prepare})
        self.addCleanup(self.close_window, window)
        window.show()
        panel = window.pages["prepare"].findChild(PreparePanel)
        self.wait_until(lambda: panel.presets.findText("温暖家居") >= 0)
        panel.presets.setCurrentIndex(panel.presets.findText("温暖家居"))
        batch_prompt = panel.prompt.toPlainText()
        self.assertIn("水彩绘本", batch_prompt)
        self.assertIn("内部设计", panel.image_prompt.toPlainText())
        panel.image_prompt.setPlainText("本款配色：浅棕，少量墨绿点色。")
        with patch("workbench_prepare.QFileDialog.getExistingDirectory", return_value=str(self.source)):
            panel.open_library.click()
            self.wait_until(lambda: panel.images.count() == 4)
        for index in (0, 1):
            panel.images.item(index).setCheckState(Qt.CheckState.Checked)
        panel.images.setCurrentRow(1)
        inherited = panel.final_prompt.toPlainText()
        self.assertEqual(inherited, batch_prompt + "\n\n本款配色：浅棕，少量墨绿点色。")
        self.assertEqual(panel.override.toPlainText(), inherited)
        panel.images.setCurrentRow(0)
        panel.override.setPlainText(batch_prompt + "\n\n本款配色：陶红。")
        spy = QSignalSpy(panel.batch_frozen)
        panel.freeze.click()
        self.wait_until(lambda: spy.count() == 1)
        candidate = load_candidate_snapshot(spy.at(0)[0])
        self.assertEqual([row["prompt"] for row in candidate["selected"]],
                         [batch_prompt + "\n\n本款配色：陶红。", inherited])
        self.assertNotIn("image_prompt", candidate["selected"][1]["params"])

    def wait_until(self, predicate):
        from PySide6.QtTest import QTest

        for _ in range(150):
            self.app.processEvents()
            if predicate():
                return
            QTest.qWait(20)
        self.fail("未收到准备页的后台结果")


if __name__ == "__main__":
    unittest.main()
