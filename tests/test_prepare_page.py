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
    def test_gallery_scan_counts_each_candidate_and_can_stop(self):
        from threading import Event

        (self.source / "说明.txt").touch()
        progress = []
        scanned = discover_source_images(self.source, on_progress=lambda count, total: progress.append((count, total)))
        self.assertEqual([row.filename for row in scanned],
                         ["7-01.png", "7-02.png", "10-1.png", "花瓶.png"])
        self.assertEqual(progress, [(count, 4) for count in range(5)])
        stop = Event()

        def report(count, total):
            if count == 1:
                stop.set()

        with self.assertRaisesRegex(ValueError, "停止"):
            discover_source_images(self.source, on_progress=report, stop_event=stop)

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

    def test_shared_reference_rejects_file_with_unsupported_suffix(self):
        from workbench_prepare import _ReferenceDropZone

        path = self.root / "reference.bin"
        Image.new("RGB", (7, 8)).save(path, "PNG")
        widget = _ReferenceDropZone()
        self.assertFalse(widget.set_path(path))
        self.assertIsNone(widget.path)

    def test_shared_group_freezes_selected_originals_with_one_reference(self):
        from PySide6.QtTest import QSignalSpy
        from workbench_prepare import build_prepare
        from workbench_ui import WorkbenchWindow

        window = WorkbenchWindow(self.workspace, page_factories={"prepare": build_prepare})
        self.addCleanup(self.close_window, window)
        panel = window.pages["prepare"].prepare
        self.assertFalse(panel.has_unfrozen_draft())
        panel._set_library(self.source, discover_source_images(self.source))
        reference = self.root / "shared-reference.png"
        Image.new("RGBA", (7, 8)).save(reference)
        group = panel._add_group("shared")
        panel._edit_group(group)
        self.assertTrue(panel.images.isVisible())
        self.assertFalse(panel.group_count.isVisible())
        self.assertFalse(panel.generated_list.isVisible())
        panel.shared_reference.set_path(reference)
        panel.images_per_task.setValue(3)
        panel.prompt.setPlainText("批量提示")
        self.assertFalse(panel.freeze.isEnabled())
        self.assertIn("勾选", panel.status.text())
        panel.images.item(0).setCheckState(Qt.CheckState.Checked)
        panel.images.item(1).setCheckState(Qt.CheckState.Checked)
        panel.images.setCurrentRow(1)
        panel.override.setPlainText("第二张提示")
        panel.shared_reference.clear()
        self.assertFalse(panel.freeze.isEnabled())
        self.assertIn("共用参考图", panel.status.text())
        panel.shared_reference.set_path(reference)
        panel.group_editor.accept()
        self.assertTrue(panel.has_unfrozen_draft())
        spy = QSignalSpy(panel.batch_frozen)
        panel.freeze.click()
        self.wait_until(lambda: spy.count() == 1)
        rows = load_candidate_snapshot(spy.at(0)[0])["selected"]
        self.assertEqual([(row["path"], row["name"], row["prompt"]) for row in rows],
                         [("7-01.png", "7-01.png", "批量提示"), ("7-02.png", "7-02.png", "第二张提示")])
        self.assertTrue(all(row["group_kind"] == "shared" and row["params"]["n"] == 3 for row in rows))
        self.assertEqual({row["reference_path"] for row in rows}, {str(reference)})
        self.assertFalse(panel.has_unfrozen_draft())
        panel.prompt.setPlainText("修改提示")
        self.assertTrue(panel.has_unfrozen_draft())

    def test_reference_zone_uses_first_valid_drop_and_preserves_selection_on_bad_file(self):
        from PySide6.QtCore import QMimeData, QPoint, QPointF, QUrl
        from PySide6.QtGui import QDragEnterEvent, QDropEvent
        from PySide6.QtWidgets import QApplication
        from workbench_prepare import _ReferenceDropZone

        zone = _ReferenceDropZone()
        invalid = self.root / "error.png"
        invalid.write_bytes(b"not an image")
        first, second = self.source / "7-01.png", self.source / "7-02.png"
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path)) for path in (invalid, first, second)])
        args = (Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        drag = QDragEnterEvent(QPoint(5, 5), *args)
        QApplication.sendEvent(zone, drag)
        self.assertTrue(drag.isAccepted())
        event = QDropEvent(QPointF(5, 5), *args)
        QApplication.sendEvent(zone, event)
        self.assertTrue(event.isAccepted())
        self.assertEqual(zone.path, first)
        self.assertIn("第一张", zone.message.text())
        self.assertFalse(zone.preview.pixmap().isNull())
        with patch("workbench_prepare.QFileDialog.getOpenFileName", return_value=(str(invalid), "")):
            zone.choose.click()
        self.assertEqual(zone.path, first)
        self.assertIn("无法读取", zone.message.text())
        with patch("workbench_prepare.QFileDialog.getOpenFileName", return_value=(str(second), "")):
            zone.choose.click()
        self.assertEqual(zone.path, second)
        zone.clear_button.click()
        self.assertIsNone(zone.path)

    def test_library_switch_retains_valid_reference_and_clears_unreadable_reference(self):
        from workbench_prepare import build_prepare
        from workbench_ui import WorkbenchWindow

        window = WorkbenchWindow(self.workspace, page_factories={"prepare": build_prepare})
        self.addCleanup(self.close_window, window)
        panel = window.pages["prepare"].prepare
        panel._set_library(self.source, discover_source_images(self.source))
        valid, broken = self.root / "valid.png", self.root / "broken.png"
        for path in (valid, broken):
            Image.new("RGB", (5, 5)).save(path)
        first = panel._add_group("shared")
        panel.shared_reference.set_path(broken)
        second = panel._add_group("shared")
        panel.shared_reference.set_path(valid)
        panel.images.item(0).setCheckState(Qt.CheckState.Checked)
        broken.write_bytes(b"not an image anymore")

        new_source = self.root / "new-source"
        new_source.mkdir()
        panel._set_library(new_source, discover_source_images(new_source))
        self.assertIsNone(first["reference_path"])
        self.assertEqual(second["reference_path"], valid)
        self.assertEqual(panel.shared_reference.path, valid)
        self.assertFalse(second["checks"])
        self.assertFalse(panel.freeze.isEnabled())

    def test_group_management_deletes_only_confirmed_selected_drafts(self):
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QMessageBox
        from workbench_prepare import build_prepare
        from workbench_ui import WorkbenchWindow

        window = WorkbenchWindow(self.workspace, page_factories={"prepare": build_prepare})
        self.addCleanup(self.close_window, window)
        panel = window.pages["prepare"].prepare
        window.show()
        panel._set_library(self.source, discover_source_images(self.source))
        shared = panel._add_group("shared")
        reference = self.root / "reference.png"
        Image.new("RGB", (5, 5)).save(reference)
        panel.shared_reference.set_path(reference)
        frozen_dir = self.workspace / "batches" / "frozen"
        frozen_dir.mkdir(parents=True)
        frozen_file = frozen_dir / "kept.dat"
        frozen_file.write_bytes(b"frozen")
        panel._add_group("text")
        panel.manage_groups.click()
        self.assertFalse(panel.delete_groups.isEnabled())
        head = panel.cards[0]["head"]
        QTest.mouseClick(head, Qt.MouseButton.LeftButton, pos=head.rect().center())
        panel.cards[2]["selected"].click()
        self.assertEqual(panel.group_stat.text(), "已选 2 / 3 组")
        with patch("workbench_prepare.QMessageBox.question",
                   side_effect=[QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]) as confirm:
            panel.delete_groups.click()
            self.assertEqual(len(panel.groups), 3)
            self.assertTrue(panel.cards[0]["selected"].isChecked())
            panel.delete_groups.click()
        self.assertEqual(confirm.call_count, 2)
        self.assertEqual(panel.groups, [shared])
        self.assertEqual(len(panel.cards), 1)
        self.assertEqual(panel.group_list.currentRow(), 0)
        self.assertFalse(panel.delete_groups.isEnabled())
        self.assertEqual(panel.shared_reference.path, reference)
        self.assertEqual(frozen_file.read_bytes(), b"frozen")
        self.assertTrue(reference.is_file())
        self.assertTrue((self.source / "7-01.png").is_file())
        panel.cards[0]["selected"].click()
        panel.manage_groups.click()
        panel.manage_groups.click()
        self.assertFalse(panel.cards[0]["selected"].isChecked())
        panel.cards[0]["selected"].click()
        with patch("workbench_prepare.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            panel.delete_groups.click()
        self.assertEqual(panel.groups, [])
        self.assertFalse(panel.freeze.isEnabled())
        self.assertTrue(reference.is_file())

    def test_generated_group_freezes_without_library_and_overrides_one_task(self):
        from PySide6.QtTest import QSignalSpy
        from workbench_prepare import build_prepare
        from workbench_ui import WorkbenchWindow

        window = WorkbenchWindow(self.workspace, page_factories={"prepare": build_prepare})
        self.addCleanup(self.close_window, window)
        panel = window.pages["prepare"].prepare
        panel._add_group("text")
        panel.group_count.setValue(80)
        panel.prompt.setPlainText("共用提示")
        panel.generated_list.setCurrentRow(7)
        panel.generated_override.setPlainText("单项提示")
        spy = QSignalSpy(panel.batch_frozen)
        panel.freeze.click()
        self.wait_until(lambda: spy.count() == 1)
        rows = load_candidate_snapshot(spy.at(0)[0])["selected"]
        self.assertEqual(len(rows), 80)
        self.assertEqual([row["prompt"] for row in rows].count("单项提示"), 1)
        self.assertTrue(all(row["group_kind"] == "text" and row["params"]["n"] == 1 for row in rows))

    def test_each_group_can_set_images_per_task(self):
        from PySide6.QtTest import QSignalSpy
        from workbench_prepare import build_prepare
        from workbench_ui import WorkbenchWindow

        window = WorkbenchWindow(self.workspace, page_factories={"prepare": build_prepare})
        self.addCleanup(self.close_window, window)
        panel = window.pages["prepare"].prepare
        panel._set_library(self.source, discover_source_images(self.source))

        panel.images.item(0).setCheckState(Qt.CheckState.Checked)
        panel.images_per_task.setValue(3)

        panel._add_group("shared")
        panel.shared_reference.set_path(self.source / "10-1.png")
        for index in (0, 1):
            panel.images.item(index).setCheckState(Qt.CheckState.Checked)
        panel.images_per_task.setValue(4)

        panel._add_group("text")
        panel.group_count.setValue(2)
        panel.images_per_task.setValue(5)
        panel.prompt.setPlainText("测试提示")
        self.assertIn(">5<", panel.request_stat.text())
        self.assertIn(">21<", panel.image_stat.text())
        for index, count in enumerate((3, 4, 5)):
            panel.group_list.setCurrentRow(index)
            self.assertEqual(panel.images_per_task.value(), count)

        spy = QSignalSpy(panel.batch_frozen)
        panel.freeze.click()
        self.wait_until(lambda: spy.count() == 1)
        rows = load_candidate_snapshot(spy.at(0)[0])["selected"]
        self.assertEqual(
            [(row["group_kind"], row["params"]["n"]) for row in rows],
            [("edit", 3), ("shared", 4), ("shared", 4), ("text", 5), ("text", 5)],
        )

    def test_group_cards_and_presets_keep_freeze_visible_at_small_width(self):
        from PySide6.QtCore import QPoint
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QPushButton
        from workbench_prepare import build_prepare
        from workbench_ui import WorkbenchWindow

        window = WorkbenchWindow(self.workspace, page_factories={"prepare": build_prepare})
        self.addCleanup(self.close_window, window)
        panel = window.pages["prepare"].prepare
        window.resize(1440, 758)
        window.show()
        panel._set_library(self.source, discover_source_images(self.source))
        panel._check_filtered()
        panel._add_group("shared")
        panel.shared_reference.set_path(self.source / "7-01.png")
        panel._check_filtered()
        panel._add_group("text")
        panel.group_count.setValue(80)
        panel.prompt.setPlainText("批量提示词")
        panel.group_list.setCurrentRow(0)
        self.wait_until(lambda: panel.prompt.isVisible())
        self.assertEqual(len(panel.cards), 3)
        self.assertTrue(panel.cards[0]["body"].isVisible())
        self.assertFalse(panel.cards[1]["body"].isVisible())
        head = panel.cards[1]["head"]
        QTest.mouseClick(head, Qt.MouseButton.LeftButton, pos=QPoint(head.width() // 2, head.height() // 2))
        self.assertTrue(panel.cards[1]["body"].isVisible())
        QTest.keyClick(head, Qt.Key.Key_Space)
        self.assertFalse(panel.cards[1]["body"].isVisible())
        self.assertFalse(hasattr(panel, "style_prompt"))
        self.assertIn("88", panel.request_stat.text())
        self.assertIn("88", panel.image_stat.text())
        sizes = panel.splitter.sizes()
        handle = panel.splitter.handle(1)
        point = handle.rect().center()
        QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=point)
        QTest.mouseMove(handle, point - QPoint(38, 0), 20)
        QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=point)
        self.assertGreater(panel.splitter.sizes()[1], sizes[1])
        edit = next(button for button in panel.cards[1]["head"].findChildren(QPushButton) if button.text() == "编辑组")
        edit.click()
        self.wait_until(panel.group_editor.isVisible)
        self.assertFalse(panel.group_count.isVisible())
        self.assertEqual(panel.shared_reference.path, self.source / "7-01.png")
        panel.group_editor.accept()
        window.resize(840, 600)
        self.wait_until(lambda: panel.presets_drawer.isVisible())
        self.assertFalse(panel.prompt.isVisible())
        self.assertTrue(panel.freeze.isVisible())
        self.assertTrue(panel.freeze.isEnabled())
        panel.presets_drawer.click()
        self.wait_until(panel.prompt.isVisible)
        panel.preset_dialog.accept()

    def test_gallery_shows_processed_and_total_before_it_is_ready(self):
        from threading import Event
        from time import monotonic, sleep
        from workbench_prepare import build_prepare
        from workbench_ui import WorkbenchWindow

        window = WorkbenchWindow(self.workspace, page_factories={"prepare": build_prepare})
        self.addCleanup(self.close_window, window)
        panel = window.pages["prepare"].prepare
        window.show()
        release = Event()

        def wait_for_scan(predicate, phase):
            deadline = monotonic() + 5
            while monotonic() < deadline:
                self.app.processEvents()
                if predicate():
                    return
                # 把执行机会留给 Qt 线程池里的 Python 扫描任务。
                sleep(0.01)
            self.fail(f"{phase}超时，当前状态：{panel.status.text()}")

        def discover(source, *, on_progress, stop_event):
            on_progress(87, 5648)
            if not release.wait(6):
                raise ValueError("未收到测试结束信号")
            return discover_source_images(source)

        with patch("workbench_prepare.QFileDialog.getExistingDirectory", return_value=str(self.source)), \
                patch("workbench_prepare.discover_source_images", side_effect=discover):
            try:
                panel.open_library.click()
                wait_for_scan(lambda: "87 / 5648" in panel.status.text(), "等待扫描进度")
                self.assertFalse(panel.open_library.isEnabled())
                self.assertTrue(panel.scan_progress.isVisible())
                self.assertEqual((panel.scan_progress.value(), panel.scan_progress.maximum()), (87, 5648))
                self.assertTrue(panel.freeze.isVisible())
            finally:
                release.set()
            wait_for_scan(panel.open_library.isEnabled, "等待扫描完成")
            self.assertFalse(panel.scan_progress.isVisible())
            self.assertEqual(panel.status.text(), "找到 4 张图片")

    def test_freezing_ignores_existing_style_preset_and_preserves_its_file(self):
        from PySide6.QtTest import QSignalSpy
        from batch_image.manifest import sha
        from workbench_prepare import build_prepare
        from workbench_ui import WorkbenchWindow

        folder = self.workspace / "style-presets"
        folder.mkdir(parents=True)
        path = folder / (sha("柔光".encode("utf-8")) + ".json")
        path.write_text('{"name":"柔光","prompt":"旧风格不应附加"}', encoding="utf-8")
        original = path.read_bytes(), path.stat().st_mtime_ns
        save_preset(self.workspace, {"name": "现用模板", "prompt": "批量提示词", "image_prompt": "逐图提示词"})
        window = WorkbenchWindow(self.workspace, page_factories={"prepare": build_prepare})
        self.addCleanup(self.close_window, window)
        panel = window.pages["prepare"].prepare
        window.show()
        self.wait_until(lambda: panel.presets.findText("现用模板") >= 0)
        panel.presets.setCurrentIndex(panel.presets.findText("现用模板"))
        panel._set_library(self.source, discover_source_images(self.source))
        panel.images.item(0).setCheckState(Qt.CheckState.Checked)
        spy = QSignalSpy(panel.batch_frozen)
        panel.freeze.click()
        self.wait_until(lambda: spy.count() == 1)
        candidate = load_candidate_snapshot(spy.at(0)[0])
        self.assertEqual(candidate["selected"][0]["prompt"], "批量提示词\n\n逐图提示词")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), original)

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

    def test_saving_dirty_preset_completes_the_requested_switch_and_new_preset(self):
        from PySide6.QtWidgets import QMessageBox
        from workbench_prepare import build_prepare
        from workbench_ui import WorkbenchWindow

        for name, prompt in (("预设 A", "提示词 A"), ("预设 B", "提示词 B")):
            save_preset(self.workspace, {"name": name, "prompt": prompt})
        window = WorkbenchWindow(self.workspace, page_factories={"prepare": build_prepare})
        self.addCleanup(self.close_window, window)
        window.show()
        panel = window.pages["prepare"].prepare
        self.wait_until(lambda: panel.presets.findText("预设 B") >= 0)

        panel.presets.setCurrentIndex(panel.presets.findText("预设 A"))
        panel.prompt.setPlainText("已修改 A")
        with patch("workbench_prepare.QMessageBox.warning", return_value=QMessageBox.StandardButton.Save):
            panel.presets.setCurrentIndex(panel.presets.findText("预设 B"))
            self.wait_until(lambda: panel.prompt.toPlainText() == "提示词 B")
            self.assertEqual(panel.presets.currentText(), "预设 B")
            panel.prompt.setPlainText("已修改 B")
            panel.image_prompt.setPlainText("逐图模板")
            panel.new_preset.click()
            self.wait_until(lambda: not panel.preset_name.text())

        self.assertIsNone(panel.presets.currentData())
        self.assertEqual(panel.prompt.toPlainText(), "")
        self.assertEqual(panel.image_prompt.toPlainText(), "")
        self.assertTrue(panel.preset_name.hasFocus())
        saved = {row["name"]: row["prompt"] for row in list_presets(self.workspace)}
        self.assertEqual((saved["预设 A"], saved["预设 B"]), ("已修改 A", "已修改 B"))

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
