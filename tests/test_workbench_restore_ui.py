import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QComboBox, QLabel, QPushButton, QSplitter, QTreeWidget, QWidget
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, "请安装桌面依赖")
class RestorePanelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait_until(self, condition, message):
        until = time.monotonic() + 8
        while time.monotonic() < until:
            self.app.processEvents()
            if condition():
                return
            time.sleep(0.01)
        self.fail(message)

    def test_minimum_window_keeps_restore_stop_and_save_action_visible(self):
        from workbench_app import build_restore_save
        from workbench_ui import WorkbenchWindow

        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        window = WorkbenchWindow(Path(scratch.name), page_factories={"restore": build_restore_save})
        self.addCleanup(window.close)
        window.resize(window.minimumSize())
        window.show()
        window.set_page("restore")
        page = window.pages["restore"]
        self.wait_until(lambda: page.isVisible(), "没有打开恢复页")
        splitter = page.findChild(QSplitter, "restoreSplitter")
        self.assertIsNotNone(splitter)
        self.assertGreater(splitter.sizes()[0], splitter.sizes()[1])
        self.assertFalse(splitter.isCollapsible(0))
        self.assertFalse(splitter.isCollapsible(1))
        for name in ("restoreStop", "exportGo"):
            action = page.findChild(QPushButton, name)
            self.assertTrue(action.isVisibleTo(window))
            self.assertTrue(window.rect().contains(action.mapTo(window, action.rect().bottomRight())))

    def test_thumbnail_reading_continues_past_forty_and_reports_unreadable_registered_image(self):
        from batch_image.manifest import sha
        from batch_image.runner import write_json
        from batch_image.workbench import create_candidate_snapshot, create_run_snapshot, record_artifact
        from PySide6.QtGui import QPixmap
        from PySide6.QtWidgets import QProgressBar
        from workbench_app import build_restore_save
        from workbench_restore import _THUMBNAILS
        from workbench_ui import WorkbenchWindow

        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        workspace = Path(scratch.name) / "workspace"
        batch = workspace / "batches" / "many"
        ids = [f"a-{i:02}" for i in range(46)]
        create_candidate_snapshot(None, [{"id": task, "group_kind": "text"} for task in ids],
                                  {"name": "测试", "prompt": "画图"}, batch)
        run_id = create_run_snapshot(batch, ids, "test", "auto", {})["run_id"]
        run = batch / "runs" / run_id
        (run / "requests").mkdir()
        for index, task in enumerate(ids):
            raw = run / "raw" / task / "001.png"
            raw.parent.mkdir(parents=True)
            if index == 45:
                raw.write_bytes(b"invalid image")
            else:
                Image.new("RGB", (12, 8), (index * 5, 0, 120)).save(raw)
            record_artifact(batch, "raw", raw, {"run_id": run_id, "task_id": task, "index": 1})
            write_json(run / "requests" / f"{task}.json", {"id": task, "state": "done", "outputs": [
                {"path": raw.relative_to(run).as_posix(), "sha256": sha(raw.read_bytes())}]})

        window = WorkbenchWindow(workspace, page_factories={"restore": build_restore_save})
        self.addCleanup(window.close)
        window.show()
        window.set_page("restore")
        page = window.pages["restore"]
        tree = page.findChild(QTreeWidget, "restoreResults")
        self.wait_until(lambda: tree.topLevelItemCount() == 46, "没有列出整个批次")
        final_readable = tree.topLevelItem(44)
        def loaded():
            images = final_readable.data(0, _THUMBNAILS)
            return bool(images) and isinstance(images[0], QPixmap)

        self.wait_until(loaded, "第 45 张可读回图仍无缩略图")
        thumbnail, = final_readable.data(0, _THUMBNAILS)
        self.assertFalse(thumbnail.isNull())
        self.assertIn("缺 1 张", tree.topLevelItem(45).text(1))
        report = page.findChild(QLabel, "restoreReadProgress")
        self.assertIn("45 / 46", report.text())
        self.assertIn("失败 1 张", report.text())
        reading_bar = page.findChild(QProgressBar, "restoreReadBar")
        recovery_bar = page.findChild(QProgressBar, "restoreProgress")
        self.assertEqual((reading_bar.value(), reading_bar.maximum()), (46, 46))
        self.assertLessEqual(recovery_bar.value(), 0)

    def test_pending_thumbnail_cannot_replace_a_newly_selected_batch(self):
        from threading import Event
        from PySide6.QtGui import QPixmap
        from batch_image.manifest import sha
        from batch_image.runner import write_json
        from batch_image.workbench import create_candidate_snapshot, create_run_snapshot, record_artifact
        from workbench_app import build_restore_save
        from workbench_restore import _THUMBNAILS, _preview
        from workbench_ui import WorkbenchWindow

        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        workspace = Path(scratch.name) / "workspace"
        for name, color in (("A", "red"), ("B", "blue")):
            batch = workspace / "batches" / name
            create_candidate_snapshot(None, [{"id": "task", "group_kind": "text", "name": name}],
                                      {"name": name, "prompt": "画图"}, batch)
            run_id = create_run_snapshot(batch, ["task"], "test", "auto", {})["run_id"]
            run = batch / "runs" / run_id
            raw = run / "raw" / "task" / "001.png"
            raw.parent.mkdir(parents=True)
            Image.new("RGB", (12, 8), color).save(raw)
            record_artifact(batch, "raw", raw, {"run_id": run_id, "task_id": "task", "index": 1})
            (run / "requests").mkdir()
            write_json(run / "requests" / "task.json", {"id": "task", "state": "done", "outputs": [
                {"path": raw.relative_to(run).as_posix(), "sha256": sha(raw.read_bytes())}]})

        first_entered, release = Event(), Event()

        def preview(image):
            if "A" in image.source.parts:
                first_entered.set()
                release.wait(5)
            return _preview(image)

        window = WorkbenchWindow(workspace, page_factories={"restore": build_restore_save})
        self.addCleanup(window.close)
        page = window.pages["restore"]
        batches = next(combo for combo in page.findChildren(QComboBox) if combo.accessibleName() == "候选批次")
        tree = page.findChild(QTreeWidget, "restoreResults")

        def current_pixmap():
            item = tree.topLevelItem(0)
            if item:
                images = item.data(0, _THUMBNAILS)
                if images and isinstance(images[0], QPixmap):
                    return images[0]
            return None

        with patch("workbench_restore._preview", side_effect=preview):
            try:
                window.show()
                window.set_page("restore")
                self.wait_until(first_entered.is_set, "A 批次缩略图没有开始加载")
                self.assertTrue(batches.isEnabled())
                batches.setCurrentIndex(batches.findData(str(workspace / "batches" / "B")))
                self.wait_until(lambda: current_pixmap() is not None, "B 批次没有独立加载")
            finally:
                release.set()
            self.assertTrue(window.pool.waitForDone(5000))
            self.app.processEvents()
        self.assertEqual(tree.topLevelItem(0).text(0), "B")
        self.assertEqual(current_pixmap().toImage().pixelColor(0, 0).blue(), 255)

    def test_text_result_can_be_saved_from_sidebar_without_creating_recovery_artifact(self):
        from batch_image.manifest import sha
        from batch_image.runner import write_json
        from batch_image.workbench import create_candidate_snapshot, create_run_snapshot, record_artifact
        from workbench_app import build_restore_save
        from workbench_ui import WorkbenchWindow

        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        workspace = root / "workspace"
        batch = workspace / "batches" / "images"
        destination = root / "saved"
        destination.mkdir()
        create_candidate_snapshot(None, [{"id": "text-1", "group_id": "text", "group_kind": "text"}],
                                  {"name": "家具", "prompt": "测试"}, batch)
        run_id = create_run_snapshot(batch, ["text-1"], "text", "auto", {})["run_id"]
        run = batch / "runs" / run_id
        image = run / "raw" / "text-1" / "001.png"
        image.parent.mkdir(parents=True)
        Image.new("RGB", (8, 8), "red").save(image)
        record_artifact(batch, "raw", image, {"run_id": run_id, "task_id": "text-1", "index": 1})
        (run / "requests").mkdir()
        write_json(run / "requests" / "text-1.json", {
            "id": "text-1", "state": "done",
            "outputs": [{"path": image.relative_to(run).as_posix(), "sha256": sha(image.read_bytes())}],
        })
        window = WorkbenchWindow(workspace, page_factories={"restore": build_restore_save})
        self.addCleanup(window.close)
        window.show()
        window.set_page("restore")
        page = window.pages["restore"]
        tree = page.findChild(QWidget, "restorePanel").findChild(QTreeWidget)
        go = page.findChild(QPushButton, "exportGo")
        directory = page.findChild(QPushButton, "exportDirectory")
        self.wait_until(lambda: go.text() == "另保存 1 张" and directory.isEnabled(), "未在侧栏列出模型回图")
        self.assertEqual(tree.topLevelItem(0).text(1), "无需对齐恢复")
        with patch("workbench_export.QFileDialog.getExistingDirectory", return_value=str(destination)), \
                patch("workbench_export.QMessageBox.exec", return_value=0):
            directory.click()
            self.assertTrue(go.isEnabled())
            go.click()
            self.wait_until(lambda: go.isEnabled() and len(list(destination.glob("*.png"))) == 1, "没有成功另保存")
        saved, = destination.glob("*.png")
        self.assertEqual(saved.read_bytes(), image.read_bytes())
        self.assertFalse((run / "restore").exists())

    def test_missing_raw_still_offers_registered_recovery_file_in_sidebar(self):
        from batch_image.manifest import sha
        from batch_image.restore_run import restore_run
        from batch_image.runner import write_json
        from batch_image.workbench import create_candidate_snapshot, create_run_snapshot, record_artifact
        from workbench_app import build_restore_save
        from workbench_ui import WorkbenchWindow

        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        library = root / "library"
        library.mkdir()
        workspace = root / "workspace"
        batch = workspace / "batches" / "images"
        destination = root / "saved"
        destination.mkdir()
        original = Image.new("RGBA", (32, 32))
        original.paste("red", (7, 7, 24, 24))
        original.save(library / "origin.png")
        create_candidate_snapshot(library, [{"id": "a", "path": "origin.png"}], {"prompt": "测试"}, batch)
        run_id = create_run_snapshot(batch, ["a"], "test", "auto", {})["run_id"]
        run = batch / "runs" / run_id
        raw = run / "raw" / "a" / "001.png"
        raw.parent.mkdir(parents=True)
        original.save(raw)
        record_artifact(batch, "raw", raw, {"run_id": run_id, "task_id": "a", "index": 1})
        (run / "requests").mkdir()
        write_json(run / "requests" / "a.json", {"id": "a", "state": "done", "outputs": [
            {"path": raw.relative_to(run).as_posix(), "sha256": sha(raw.read_bytes())}]})
        restored, = restore_run(batch, run_id)
        expected = Path(restored["restored_path"]).read_bytes()
        raw.unlink()

        window = WorkbenchWindow(workspace, page_factories={"restore": build_restore_save})
        self.addCleanup(window.close)
        window.resize(840, 600)
        window.show()
        window.set_page("restore")
        page = window.pages["restore"]
        tree = page.findChild(QWidget, "restorePanel").findChild(QTreeWidget)
        go = page.findChild(QPushButton, "exportGo")
        directory = page.findChild(QPushButton, "exportDirectory")
        kind = page.findChild(QComboBox, "exportKind")
        self.wait_until(lambda: tree.topLevelItemCount() == 1 and directory.isEnabled(), "没有加载任务状态")
        self.assertIn("缺 1 张", tree.topLevelItem(0).text(1))
        self.assertFalse(page.findChild(QPushButton, "primary").isEnabled())
        self.assertEqual(go.text(), "另保存 1 张")
        kind.setCurrentIndex(kind.findData("raw"))
        self.wait_until(directory.isEnabled, "没有加载原始回图")
        self.assertEqual(go.text(), "另保存 0 张")
        kind.setCurrentIndex(kind.findData("restore"))
        self.wait_until(lambda: go.text() == "另保存 1 张" and directory.isEnabled(), "未重新显示恢复稿")
        with patch("workbench_export.QFileDialog.getExistingDirectory", return_value=str(destination)), \
                patch("workbench_export.QMessageBox.exec", return_value=0):
            directory.click()
            go.click()
            self.wait_until(lambda: go.isEnabled() and len(list(destination.glob("*.png"))) == 1, "未读到另保存的恢复稿")
        saved, = destination.glob("*.png")
        self.assertEqual(saved.read_bytes(), expected)

    def test_detects_across_runs_and_reuses_records_then_restores_only_the_picked_warning(self):
        from batch_image.manifest import read_json, sha
        from batch_image.runner import write_json
        from batch_image.workbench import create_candidate_snapshot, create_run_snapshot, record_artifact
        from workbench_app import build_restore_save
        from workbench_ui import WorkbenchWindow

        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        workspace = root / "workspace"
        batch = workspace / "batches" / "images"
        library = root / "library"
        library.mkdir()
        tasks = ("透明", "不透明")
        original = Image.new("RGBA", (1024, 1024))
        original.paste("#1188ff", (275, 330, 750, 875))
        for label in tasks:
            original.save(library / f"{label}.png")
        task_ids = dict(zip(tasks, ("1-1", "2-1")))
        create_candidate_snapshot(library, [{"id": task_ids[label], "path": f"{label}.png"} for label in tasks],
                                  {"prompt": "测试"}, batch)

        run_ids = {}
        for label in tasks:
            task_id = task_ids[label]
            run_id = create_run_snapshot(batch, [task_id], label, "transparent", {})["run_id"]
            run_ids[label] = run_id
            run = batch / "runs" / run_id
            raw = run / "raw" / task_id / "001.png"
            raw.parent.mkdir(parents=True)
            if label == "透明":
                original.resize((1248, 1248)).save(raw)
            else:
                Image.new("RGB", (1248, 1248), (39, 43, 55)).save(raw)
            record_artifact(batch, "raw", raw, {"run_id": run_id, "task_id": task_id, "index": 1})
            (run / "requests").mkdir()
            write_json(run / "requests" / f"{task_id}.json", {
                "id": task_id, "state": "done",
                "outputs": [{"path": raw.relative_to(run).as_posix(), "sha256": sha(raw.read_bytes())}],
            })

        window = WorkbenchWindow(workspace, page_factories={"restore": build_restore_save})

        def close_window():
            window.close()
            self.wait_until(lambda: not window.isVisible(), "工作台未关闭")

        self.addCleanup(close_window)
        window.show()
        window.set_page("restore")
        panel = window.findChild(QWidget, "restorePanel")
        tree = panel.findChild(QTreeWidget)
        run_combo = next(combo for combo in panel.findChildren(QComboBox) if combo.accessibleName() == "提交运行")
        buttons = {button.text(): button for button in window.pages["restore"].findChildren(QPushButton)}
        scan, restore = buttons["检测本批次"], buttons["恢复所选图片"]

        def shown(label):
            return next(tree.topLevelItem(i) for i in range(tree.topLevelItemCount())
                        if tree.topLevelItem(i).text(0).startswith(f"{label}.png"))

        def note_contains(text):
            return any(text in label.text() for label in panel.findChildren(QLabel))

        self.wait_until(lambda: tree.topLevelItemCount() == 2 and scan.isEnabled(), "没有列出两次运行")
        self.assertEqual(tree.columnCount(), 2)
        self.assertEqual(shown("不透明").text(1), "未检测")
        shown("透明").setCheckState(0, Qt.CheckState.Unchecked)
        run_combo.setCurrentIndex(run_combo.findData(run_ids["不透明"]))
        self.wait_until(lambda: tree.topLevelItemCount() == 1 and scan.isEnabled(), "没有切换到不透明运行")
        scan.click()
        report = batch / "detection-report.json"
        self.wait_until(lambda: scan.isEnabled() and note_contains("已检测 2 张 · 技术告警 1 张"), "未检测全部运行")
        self.assertEqual(shown("不透明").text(1), "技术告警")
        self.assertEqual(len(read_json(report)["rows"]), 2)
        self.assertFalse(any((batch / "runs" / run / "restore").exists() for run in run_ids.values()))
        before = report.read_bytes()
        before_mtime = report.stat().st_mtime_ns
        scan.click()
        self.wait_until(lambda: scan.isEnabled() and note_contains("复用 2 张"), "重复检测未复用记录")
        self.assertEqual(report.read_bytes(), before)
        self.assertEqual(report.stat().st_mtime_ns, before_mtime)

        run_combo.setCurrentIndex(0)
        self.wait_until(lambda: tree.topLevelItemCount() == 2 and restore.isEnabled(), "没有恢复两次运行的列表")
        self.assertEqual(shown("透明").checkState(0), Qt.CheckState.Unchecked)
        self.assertEqual(shown("透明").text(1), "通过")
        restore.click()
        self.wait_until(lambda: restore.isEnabled() and note_contains("已有 1 张恢复稿可另保存"), "告警拦截了恢复")
        cards = window.findChild(QWidget, "exportGallery")
        self.wait_until(lambda: len(cards.findChildren(QWidget, "exportCard")) == 1, "下方另保存未载入新恢复稿")
        self.assertFalse((batch / "runs" / run_ids["透明"] / "restore").exists())
        entry = next(row for row in read_json(report)["rows"] if row["run_id"] == run_ids["不透明"])
        self.assertTrue(entry["diagnostics"]["issues"])
        with Image.open(entry["restored_path"]) as recovered:
            self.assertEqual(recovered.size, (1024, 1024))
            self.assertEqual(recovered.convert("RGBA").getpixel((512, 512)), (39, 43, 55, 255))
