import hashlib
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from PIL import Image

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/batch-image/scripts'))

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QWidget
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, '请安装桌面依赖')
class ExportGalleryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from batch_image.runner import Batch
        from workbench_export import build_export
        from workbench_ui import WorkbenchWindow

        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.sources = []
        paths = []
        for name, ids in [('甲批次', [*(f'22-{i}' for i in range(1, 26)), '23-1']), ('乙批次', ['22-1'])]:
            path = self.root / 'runs' / name
            tasks = [{'id': task_id} for task_id in ids]
            batch = Batch(path)
            batch.init({'batch_dir': str(path), 'requests': tasks, 'concurrency': 4})
            for task in tasks:
                relative = f'images/{task["id"]}/001.png'
                source = path / relative
                source.parent.mkdir()
                Image.new('RGBA', (24, 22), (70, 140, 100, 255)).save(source)
                batch.set(task, 'done', outputs=[{'path': relative, 'sha256': hashlib.sha256(source.read_bytes()).hexdigest()}])
                self.sources.append(source)
            paths.append(path)
        self.window = WorkbenchWindow(self.root / 'workspace', page_factories={'export': build_export},
                                      legacy_batches=paths)
        self.addCleanup(self.close_window)
        self.window.resize(840, 600)
        self.window.show()
        self.window.set_page('export')
        self.wait_until(lambda: self.widget('exportBatches') and self.widget('exportBatches').count() >= 2,
                        '旧批次未加载到左侧目录')

    def widget(self, name):
        return self.window.findChild(QWidget, name)

    def close_window(self):
        self.window.close()
        self.wait_until(lambda: not self.window.isVisible(), '窗口未关闭')

    def wait_until(self, predicate, message):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(0.01)
        self.fail(message)

    def choose_batch(self, name):
        batches = self.widget('exportBatches')
        for i in range(batches.count()):
            if name in batches.item(i).text():
                batches.setCurrentRow(i)
                return
        self.fail(f'未找到批次：{name}')

    def cards(self):
        return self.widget('exportGallery').findChildren(QWidget, 'exportCard')

    def test_group_scope_picks_both_pages_and_preserves_other_batches(self):
        self.choose_batch('甲批次')
        group = self.widget('exportRange')
        group.setCurrentIndex(group.findText('第 22 组', Qt.MatchFlag.MatchStartsWith))
        self.wait_until(lambda: len(self.cards()) == 24 and any(not card.icon().isNull() for card in self.cards()),
                        '缩略图未在后台加载')
        self.assertLess(self.cards()[1].y(), self.cards()[-1].y())
        self.assertEqual(self.cards()[0].y(), self.cards()[1].y(), '最低窗口宽度应仍能并排显示两张卡片')
        self.assertTrue(self.widget('exportGo').isVisible())
        self.widget('exportSelectRange').click()
        self.assertEqual(self.widget('exportPickedCount').text(), '已选 25 张')
        self.widget('exportNext').click()
        self.wait_until(lambda: len(self.cards()) == 1, '第二页没有显示最后一张图')
        self.assertTrue(self.cards()[0].isChecked())

        search = self.widget('exportSearch')
        search.setText('乙批次')
        self.choose_batch('乙批次')
        self.wait_until(lambda: len(self.cards()) == 1 and not self.cards()[0].isChecked(), '没有切到乙批次')
        self.cards()[0].click()
        review = self.widget('exportReview')
        self.assertEqual(review.topLevelItemCount(), 2)
        self.assertEqual(self.widget('exportPickedCount').text(), '已选 26 张')
        self.assertIn('乙批次', review.topLevelItem(0).text(0))

        search.clear()
        self.choose_batch('甲批次')
        group.setCurrentIndex(group.findText('第 22 组', Qt.MatchFlag.MatchStartsWith))
        self.widget('exportDeselectRange').click()
        self.assertEqual(self.widget('exportPickedCount').text(), '已选 1 张')
        self.assertIn('乙批次', review.topLevelItem(0).text(0))
        review.setCurrentItem(review.topLevelItem(0).child(0))
        self.widget('exportRemove').click()
        self.assertFalse(self.widget('exportGo').isEnabled())
        self.assertTrue(all(path.is_file() for path in self.sources))

    def test_confirmed_directory_and_gallery_option_control_export(self):
        self.choose_batch('乙批次')
        self.wait_until(lambda: len(self.cards()) == 1, '乙批次图库没有显示图片')
        self.cards()[0].click()
        target = self.root / '导出结果'
        self.assertFalse(self.widget('exportGo').isEnabled())
        with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(target), '')):
            self.widget('exportDirectory').click()
        self.widget('exportOverview').setChecked(False)
        with patch.object(QMessageBox, 'exec', return_value=0):
            self.widget('exportGo').click()
            self.wait_until(lambda: (target / 'export.json').is_file() and self.widget('exportDirectory').isEnabled(),
                            '选择的目录没有收到导出结果')
        self.assertEqual(len(list(target.glob('*.png'))), 1)
        self.assertFalse((target / 'index.html').exists())
        self.assertTrue(all(path.is_file() for path in self.sources))
