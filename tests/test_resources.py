import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))

from batch_image.workbench import batch_operation, create_candidate_snapshot, create_run_snapshot, record_artifact
from batch_image.workbench_resources import cleanup_resources, copy_artifacts, export_legacy_with_registration, list_resources


class ResourceFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.library = self.root / "library"
        self.library.mkdir()
        self.image = self.library / "a.png"
        Image.new("RGBA", (8, 8), "red").save(self.image)
        self.batch, self.run = self.freeze("one", self.library)

    def freeze(self, name, library, original="a.png"):
        batch = self.workspace / "batches" / name
        create_candidate_snapshot(library, [{"id": "a", "path": original}], {"prompt": "test"}, batch)
        run = create_run_snapshot(batch, ["a"], "image", "auto", {})
        return batch, run["run_id"]

    def artifact(self, kind, *, batch=None, run=None, own=False):
        batch, run = batch or self.batch, run or self.run
        path = batch / "runs" / run / kind / "001.png"
        path.parent.mkdir()
        path.write_bytes(self.image.read_bytes())
        row = record_artifact(batch, kind, path, {"run_id": run, "task_id": "a"},
                              **({"owned_dirs": [path.parent]} if own else {}))
        return path, row["id"]


class ResourceTest(ResourceFixture):
    def test_legacy_export_registration_is_new_only_and_does_not_touch_old_batch(self):
        import hashlib
        from types import SimpleNamespace
        from batch_image.export import export_results
        from batch_image.runner import Batch

        batch = Batch(self.root / "legacy")
        task = {"id": "a"}
        batch.init({"batch_dir": str(batch.folder), "concurrency": 1, "requests": [task]})
        raw = batch.images / "a" / "001.png"
        raw.parent.mkdir()
        raw.write_bytes(self.image.read_bytes())
        batch.set(task, "done", outputs=[{"path": "images/a/001.png",
                                         "sha256": hashlib.sha256(raw.read_bytes()).hexdigest()}])
        out = self.root / "legacy-export"
        def write():
            return export_results(SimpleNamespace(
                batches=[batch.folder], selected_images=None, all=True, groups=None, range=None,
                ids=None, output_dir=out, preview=False, thumbnails=True, no_gallery=False,
            ))
        with self.assertRaises(ValueError):
            export_legacy_with_registration(self.workspace, [batch.folder], self.library / "output", write)
        write()
        with self.assertRaises(ValueError):
            export_legacy_with_registration(self.workspace, [batch.folder], out, write)
        self.assertFalse(list_resources(self.workspace)["items"])
        out = self.root / "new-export"
        report = export_legacy_with_registration(self.workspace, [batch.folder], out, write)
        self.assertEqual(report["copied_images"], 1)
        rows = list_resources(self.workspace)["items"]
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(item["batch"] == str(batch.folder) for item in rows))
        keep = out / "unregistered.png"
        keep.write_bytes(b"keep")
        self.assertCountEqual(cleanup_resources(self.workspace, rows)["deleted"], [x["id"] for x in rows])
        self.assertTrue(keep.is_file() and raw.is_file())
        self.assertFalse((out / "thumbnails").exists())

    def test_removes_only_empty_owned_directories(self):
        raw, raw_id = self.artifact("raw", own=True)
        restore, restore_id = self.artifact("restore")
        compare, compare_id = self.artifact("compare", own=True)
        user_file = compare.with_name("keep.txt")
        user_file.write_text("keep")
        result = cleanup_resources(self.workspace, [raw_id, restore_id, compare_id])
        self.assertEqual(result["deleted"], [raw_id, restore_id, compare_id])
        self.assertFalse(raw.parent.exists())
        self.assertTrue(restore.parent.is_dir() and user_file.is_file())

    def test_aggregates_and_cleans_only_explicit_registered_file(self):
        raw, raw_id = self.artifact("raw")
        restore, restore_id = self.artifact("restore")
        extra = raw.with_name("unregistered.png")
        extra.write_bytes(b"keep")
        report = list_resources(self.workspace)
        self.assertEqual(report["total_bytes"], raw.stat().st_size + restore.stat().st_size)
        self.assertEqual(report["by_kind"]["restore"]["count"], 1)
        result = cleanup_resources(self.workspace, [raw_id, str(extra)])
        self.assertEqual(result["deleted"], [raw_id])
        self.assertEqual(result["skipped"][0]["reason"], "unregistered")
        self.assertFalse(raw.exists())
        self.assertTrue(extra.exists() and restore.exists() and self.image.exists())
        rows = {row["id"]: row for row in list_resources(self.workspace)["items"]}
        self.assertEqual((rows[raw_id]["status"], rows[restore_id]["status"]), ("missing", "present"))
        self.assertTrue((self.batch / "runs" / self.run / "run.json").is_file())

    def test_revalidates_after_preview_and_refuses_busy_batch(self):
        raw, raw_id = self.artifact("raw")
        restore, restore_id = self.artifact("restore")
        self.assertEqual(len(list_resources(self.workspace)["items"]), 2)
        replacement = raw.with_name("replace.png")
        replacement.write_bytes(raw.read_bytes())
        replacement.replace(raw)
        with batch_operation(self.batch):
            locked = cleanup_resources(self.workspace, [restore_id])
        self.assertEqual(locked["skipped"][0]["reason"], "busy")
        result = cleanup_resources(self.workspace, [raw_id])
        self.assertEqual(result["skipped"][0]["reason"], "replaced")
        self.assertTrue(raw.exists() and restore.exists())

    def test_cross_batch_copies_into_shared_folder_without_overwriting_and_registers_thumbnail(self):
        raw, raw_id = self.artifact("raw")
        batch2, run2 = self.freeze("two", self.library)
        _, restore_id = self.artifact("restore", batch=batch2, run=run2)
        shared = self.root / "shared"
        shared.mkdir()
        existing = shared / "a__001.png"
        existing.write_bytes(b"keep")
        report = copy_artifacts(self.workspace, [raw_id, restore_id], shared, thumbnails=True)
        self.assertEqual(report["copied_images"], 2)
        self.assertEqual(len(report["files"]), 5)
        self.assertEqual({row["batch"] for row in report["files"]}, {str(self.batch), str(batch2)})
        self.assertEqual(list_resources(self.workspace)["by_kind"]["exports"]["count"], 5)
        gallery = Path(report["gallery"])
        self.assertIn("thumbnails/", gallery.read_text(encoding="utf-8"))
        self.assertEqual(existing.read_bytes(), b"keep")
        ids = [row["id"] for row in report["files"]]
        self.assertCountEqual(cleanup_resources(self.workspace, ids)["deleted"], ids)
        self.assertTrue(existing.exists() and raw.exists())
        self.assertFalse((shared / "thumbnails").exists())

    def test_later_freeze_protects_export_directory_of_another_batch(self):
        _, raw_id = self.artifact("raw")
        target = self.root / "external"
        [row] = copy_artifacts(self.workspace, [raw_id], target)["files"]
        (target / "a.png").write_bytes(self.image.read_bytes())
        self.freeze("other", target)
        report = cleanup_resources(self.workspace, [row["id"]])
        self.assertEqual(report["skipped"][0]["reason"], "protected_source")
        self.assertTrue(Path(row["path"]).exists())
        with self.assertRaises(ValueError):
            copy_artifacts(self.workspace, [raw_id], target)

    def test_does_not_export_from_a_link_replacing_an_artifact(self):
        raw, raw_id = self.artifact("raw")
        raw.unlink()
        try:
            raw.symlink_to(self.image)
        except OSError:
            if os.name != "nt":
                raise
            self.skipTest("系统不允许创建文件符号链接")
        result = cleanup_resources(self.workspace, [raw_id])
        self.assertFalse(result["deleted"])
        self.assertTrue(self.image.exists() and raw.is_symlink())
        self.assertEqual(copy_artifacts(self.workspace, [raw_id], self.root / "out")["copied_images"], 0)

    def test_copy_ignores_restore_identity_but_cleanup_preserves_modified_original(self):
        restore, restore_id = self.artifact("restore")
        Image.new("RGBA", (8, 8), "blue").save(restore)
        result = copy_artifacts(self.workspace, [restore_id], self.root / "out")
        self.assertEqual(result["copied_images"], 1)
        self.assertEqual(Path(result["files"][0]["path"]).read_bytes(), restore.read_bytes())
        self.assertEqual(cleanup_resources(self.workspace, [restore_id])["deleted"], [])

    def test_save_restore_uses_original_name_and_skips_occupied_numbers(self):
        original = self.library / "xx_xx # %.jpg"
        Image.new("RGB", (8, 8), "red").save(original)
        batch, run = self.freeze("complete-name", self.library, original.name)
        restore, restore_id = self.artifact("restore", batch=batch, run=run)
        target = self.root / "save"
        first_report = copy_artifacts(self.workspace, [restore_id], target, thumbnails=True)
        first, thumbnail, gallery = first_report["files"]
        self.assertEqual(first["export_name"], "xx_xx # %.png")
        self.assertEqual(thumbnail["export_name"], first["export_name"])
        html = Path(gallery["path"]).read_text(encoding="utf-8")
        self.assertIn('href="xx_xx%20%23%20%25.png"', html)
        self.assertIn('src="thumbnails/xx_xx%20%23%20%25.png"', html)
        occupied = target / "XX_XX # %__02.PNG"
        occupied.write_bytes(b"keep")

        [second] = copy_artifacts(self.workspace, [restore_id], target)["files"]

        self.assertEqual(second["export_name"], "xx_xx # %__03.png")
        self.assertEqual(occupied.read_bytes(), b"keep")
        self.assertEqual(Path(first["path"]).read_bytes(), restore.read_bytes())
        self.assertEqual(Path(second["path"]).read_bytes(), restore.read_bytes())

    def test_save_multiple_restores_with_same_original_name_and_keeps_raw_naming(self):
        _, raw_id = self.artifact("raw")
        _, first_id = self.artifact("restore")
        other_batch, other_run = self.freeze("second", self.library)
        _, second_id = self.artifact("restore", batch=other_batch, run=other_run)
        target = self.root / "save"

        report = copy_artifacts(self.workspace, [first_id, second_id, raw_id], target)

        self.assertCountEqual([item["export_name"] for item in report["files"]],
                              ["a.png", "a__02.png", "a__001.png"])

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtWidgets import QApplication
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, "请安装桌面依赖")
class ResourcePageTest(ResourceFixture):
    def test_resource_branch_toggles_from_wider_indicator_zone(self):
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        from workbench_resource_ui import build_resources
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        self.artifact("raw")
        window = WorkbenchWindow(self.workspace, page_factories={"resources": build_resources})
        self.addCleanup(window.close)
        window.set_page("resources")
        window.show()
        tree = window.pages["resources"].resource_panel.tree
        for _ in range(150):
            app.processEvents()
            if tree.topLevelItemCount():
                break
            time.sleep(0.020)
        self.assertEqual(tree.topLevelItemCount(), 1)
        batch = tree.topLevelItem(0)
        self.assertTrue(batch.isExpanded())
        at = QPoint(23, tree.visualItemRect(batch).center().y())
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=at)
        self.assertFalse(batch.isExpanded())
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=at)
        self.assertTrue(batch.isExpanded())

    def test_category_cleanup_requires_confirmation_and_refreshes(self):
        from unittest.mock import patch
        from PySide6.QtWidgets import QDialog
        from workbench_resource_ui import build_resources
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        raw, raw_id = self.artifact("raw")
        restored, _ = self.artifact("restore")
        window = WorkbenchWindow(self.workspace, page_factories={"resources": build_resources})
        self.addCleanup(window.close)
        window.set_page("resources")
        window.show()
        panel = window.pages["resources"].resource_panel

        def wait(predicate):
            for _ in range(150):
                app.processEvents()
                if predicate():
                    return
                time.sleep(0.020)
            self.fail(f"资源页未完成后台操作：{panel.status.text()}；{panel.status.toolTip()}；"
                      f"任务 {len(window._jobs)}，关闭 {window._closing}，文件 {raw.exists()}")

        wait(lambda: panel.cleanup.isEnabled())
        panel.kind_filter.setCurrentIndex(panel.kind_filter.findData("raw"))
        with patch.object(QDialog, "exec", return_value=QDialog.DialogCode.Rejected):
            panel.cleanup.click()
        self.assertTrue(raw.exists())
        with patch.object(QDialog, "exec", return_value=QDialog.DialogCode.Accepted):
            panel.cleanup.click()
            wait(lambda: panel.rows[raw_id]["status"] == "missing")
        self.assertFalse(raw.exists())
        self.assertTrue(restored.exists())
