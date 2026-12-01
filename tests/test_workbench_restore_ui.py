import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest

from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QComboBox, QLabel, QPushButton, QTreeWidget, QWidget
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
        buttons = {button.text(): button for button in panel.findChildren(QPushButton)}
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
