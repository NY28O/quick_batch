import json
import hashlib
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/batch-image/scripts'))

try:
    from PySide6.QtWidgets import QApplication
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, '请安装桌面依赖')
class WorkbenchWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_navigate_four_pages_without_network_or_writes(self):
        from workbench_ui import WorkbenchWindow

        with tempfile.TemporaryDirectory() as directory, patch.object(socket, 'getaddrinfo', side_effect=AssertionError('离线窗口不应联网')):
            workspace = Path(directory) / 'workspace'
            window = WorkbenchWindow(workspace)
            try:
                self.assertNotIn('export', window.navigation_buttons)
                for index, (key, title) in enumerate((('prepare', '批次准备'), ('submit', '批量提交'), ('restore', '图片恢复与另保存'), ('resources', '资源管理'))):
                    window.navigation_buttons[key].click()
                    self.assertEqual(window.current_page, key)
                    self.assertEqual(window.stack.currentIndex(), index)
                    self.assertIn(title, window.breadcrumb.text())
                self.assertFalse(workspace.exists())
            finally:
                window.close()

    def test_smoke_report_contains_verified_transitions(self):
        from workbench_app import smoke_test

        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / 'report.json'
            self.assertEqual(smoke_test(report), 0)
            self.assertEqual(json.loads(report.read_text(encoding='utf-8'))['pages'], ['prepare', 'submit', 'restore', 'resources'])

    def test_fast_navigation_shows_target_and_skips_stale_enter_callback(self):
        from PySide6.QtTest import QTest
        from workbench_ui import WorkbenchWindow

        invoked = []

        def factory(name):
            def build(window, page):
                page.on_enter = lambda: invoked.append(("enter", name, page.isVisible()))
                page.on_leave = lambda: invoked.append(("leave", name, page.isVisible()))
            return build

        with tempfile.TemporaryDirectory() as directory:
            window = WorkbenchWindow(Path(directory),
                                     page_factories={name: factory(name) for name in ("submit", "restore")})
            try:
                window.show()
                QTest.qWait(1)
                window.navigation_buttons["submit"].click()
                self.assertFalse(window.pages["prepare"].isVisible())
                self.assertTrue(window.pages["submit"].isVisible())
                self.assertEqual(invoked, [])
                window.navigation_buttons["restore"].click()
                self.assertFalse(window.pages["submit"].isVisible())
                self.assertTrue(window.pages["restore"].isVisible())
                QTest.qWait(1)
                self.assertEqual(invoked, [("leave", "submit", False), ("enter", "restore", True)])
            finally:
                window.close()

    def test_cross_batch_export_keeps_existing_results_and_avoids_same_name(self):
        from PIL import Image
        from batch_image.runner import Batch
        from batch_image.workbench_resources import list_resources
        from workbench_export import open_legacy_batches, copy_legacy_selection

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            for name, color in [('a', 'red'), ('b', 'blue')]:
                path = workspace / 'runs' / name
                batch = Batch(path)
                task = {'id': '22-1'}
                batch.init({'batch_dir': str(path), 'requests': [task], 'concurrency': 4})
                image = path / 'images' / '22-1' / '001.png'
                image.parent.mkdir()
                Image.new('RGB', (3, 4), color).save(image)
                batch.set(task, 'done', outputs=[{'path': 'images/22-1/001.png', 'sha256': hashlib.sha256(image.read_bytes()).hexdigest()}])
            catalog = open_legacy_batches(workspace / 'runs')
            selected = [image for entry in catalog.batches for image in entry.images]
            target = workspace / 'export'
            report = copy_legacy_selection(selected, target, True, workspace)
            self.assertEqual(report['copied_images'], 2)
            self.assertEqual(report['thumbnail_images'], 2)
            files = {row['file'] for row in report['files']}
            self.assertEqual(files, {'22-1__001.png', '22-1__001__2.png'})
            self.assertTrue(all(image.source.is_file() for image in selected))
            self.assertTrue((target / 'index.html').is_file())
            recorded = list_resources(workspace)["items"]
            self.assertEqual(len(recorded), 6)
            self.assertTrue(all(row["kind"] == "exports" and row["status"] == "present" for row in recorded))
