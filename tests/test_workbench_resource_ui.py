import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest

from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QSplitter
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, "请安装桌面依赖")
class ResourcePanelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_space_and_delete_scope_follow_kind_filter_in_minimum_window(self):
        from batch_image.workbench import create_candidate_snapshot, create_run_snapshot, record_artifact
        from workbench_resource_ui import build_resources
        from workbench_ui import WorkbenchWindow

        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        workspace = root / "workspace"
        batch = workspace / "batches" / "demo"
        library = root / "library"
        library.mkdir()
        original = library / "a.png"
        Image.new("RGB", (32, 32), "red").save(original)
        create_candidate_snapshot(library, [{"id": "a", "path": "a.png"}], {"prompt": "改图"}, batch)
        run = create_run_snapshot(batch, ["a"], "example", "auto", {})["run_id"]
        for kind in ("raw", "restore"):
            path = batch / "runs" / run / kind / "a" / "001.png"
            path.parent.mkdir(parents=True)
            path.write_bytes(original.read_bytes())
            record_artifact(batch, kind, path, {"run_id": run, "task_id": "a"})

        window = WorkbenchWindow(workspace, page_factories={"resources": build_resources})
        self.addCleanup(window.close)
        window.resize(window.minimumSize())
        window.show()
        window.set_page("resources")
        panel = window.pages["resources"].resource_panel
        until = monotonic() + 8
        while monotonic() < until and panel.busy:
            self.app.processEvents()
            sleep(0.01)
        self.assertFalse(panel.busy)
        splitter = panel.findChild(QSplitter, "resourceSplitter")
        self.assertGreater(splitter.sizes()[0], splitter.sizes()[1])
        self.assertIn(f"{2 * original.stat().st_size} 字节", panel.space_total.text())
        panel.kind_filter.setCurrentIndex(panel.kind_filter.findData("raw"))
        self.assertIn(f"{original.stat().st_size} 字节", panel.space_total.text())
        self.assertEqual([row["kind"] for row in panel.visible_rows], ["raw"])
        leaf = panel.tree.topLevelItem(0).child(0).child(0).child(0)
        self.assertFalse(panel.delete_selection.isEnabled())
        leaf.setCheckState(0, Qt.CheckState.Checked)
        self.assertTrue(panel.delete_selection.isEnabled())
        self.assertTrue(panel.cleanup.isVisibleTo(window))
        self.assertTrue(window.rect().contains(panel.cleanup.mapTo(window, panel.cleanup.rect().bottomRight())))
