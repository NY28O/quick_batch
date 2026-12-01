import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/batch-image/scripts'))

from batch_image.capabilities import Gateway
from batch_image.submission import execute_run, preview_run, run_status
from batch_image.workbench import create_candidate_snapshot, scan_resources

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
try:
    from PySide6.QtWidgets import QApplication
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, '请安装桌面依赖')
class SubmitPageTests(unittest.TestCase):
    def test_running_list_keeps_scroll_arrows_and_checkbox_stays_locked(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication, QAbstractButton, QStyle, QStyleOptionSlider
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            window = WorkbenchWindow(Path(folder), page_factories={"submit": build_submit}, smoke=True)
            try:
                window.show()
                window.set_page("submit")
                controller = window.pages["submit"].submit
                tasks = [{"id": f"image-{index}", "path": f"{index}.png"} for index in range(75)]
                with patch("workbench_submit.list_workbench_runs", return_value=[]):
                    controller.batch.addItem("测试批次", (Path(folder), {"selected": tasks}))
                controller.busy = True
                controller.update_buttons()
                app.processEvents()
                self.assertFalse(controller.all.isEnabled())
                self.assertTrue(controller.tasks.isEnabled())
                self.assertFalse(controller.tasks.item(0, 0).flags() & Qt.ItemFlag.ItemIsUserCheckable)
                scrollbar = controller.tasks.verticalScrollBar()
                corner = next(child for child in controller.tasks.findChildren(QAbstractButton)
                              if child.metaObject().className() == 'QTableCornerButton')
                color = corner.grab().toImage().pixelColor(corner.width() // 2, corner.height() // 2)
                self.assertLess(color.lightness(), 80)
                self.assertTrue(scrollbar.isVisible() and scrollbar.isEnabled())
                self.assertGreater(scrollbar.maximum(), 0)
                option = QStyleOptionSlider()
                scrollbar.initStyleOption(option)
                down = scrollbar.style().subControlRect(QStyle.ComplexControl.CC_ScrollBar, option,
                                                         QStyle.SubControl.SC_ScrollBarAddLine, scrollbar)
                self.assertFalse(down.isEmpty())
                QTest.mouseClick(scrollbar, Qt.MouseButton.LeftButton, pos=down.center())
                self.assertGreater(scrollbar.value(), 0)
                old = scrollbar.value()
                controller.show_row({"id": "image-0", "state": "done", "elapsed_seconds": 10})
                self.assertEqual(scrollbar.value(), old)
                controller.busy = False
                controller.update_buttons()
                self.assertTrue(controller.tasks.item(0, 0).flags() & Qt.ItemFlag.ItemIsUserCheckable)
            finally:
                window.close()

    def test_only_highlighted_uncertain_rows_can_be_retried(self):
        from PySide6.QtCore import QItemSelectionModel
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            window = WorkbenchWindow(root, page_factories={"submit": build_submit}, smoke=True)
            try:
                c = window.pages["submit"].submit
                selected = [{"id": task_id, "path": task_id + ".png"} for task_id in ('ok', 'review', 'other')]
                statuses = {'counts': {'done': 1, 'uncertain': 2}, 'requests': [
                    {'id': 'ok', 'state': 'done'}, {'id': 'review', 'state': 'uncertain'},
                    {'id': 'other', 'state': 'uncertain'}]}
                with patch('workbench_submit.run_status', return_value=statuses), \
                        patch('workbench_submit.list_workbench_runs', return_value=[{'run_id': 'r' * 32, 'model': 'fixture'}]):
                    c.batch.addItem('测试', (root, {'selected': selected}))
                    c.run.setCurrentIndex(1)
                    self.assertTrue(c.review_uncertain.isEnabled())
                    self.assertFalse(c.retry_uncertain.isEnabled())
                    c.tasks.selectRow(0)
                    self.assertFalse(c.retry_uncertain.isEnabled())
                    flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
                    c.tasks.selectionModel().select(c.tasks.model().index(1, 1), flags)
                    self.assertTrue(c.retry_uncertain.isEnabled())
                    self.assertEqual(c.selected_uncertain_ids(), ['review'])
            finally:
                window.close()

    def test_review_button_checks_locally_and_retry_requires_confirmation(self):
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QMessageBox
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            window = WorkbenchWindow(root, page_factories={'submit': build_submit}, smoke=True)
            try:
                panel = window.pages['submit'].submit
                source = 'a' * 32
                child = 'b' * 32
                history = [{'run_id': source, 'model': 'fixture'}]
                waiting = {'counts': {'uncertain': 1}, 'requests': [{'id': 'review', 'state': 'uncertain'}]}
                finished = {'run_id': child, 'counts': {'done': 1}, 'requests': [{'id': 'review', 'state': 'done'}]}
                details = {'rows': [{'id': 'review', 'message': '本地没有足量回图', 'valid_images': 0,
                                     'expected_images': 1}], 'promoted': 0, 'remaining': 1}
                preview = {'conflicts': [], 'task_count': 1, 'expected_images': 1, 'model': 'fixture',
                           'retry_warning': '重跑可能重复计费。'}

                def wait_for_text(fragment):
                    for _ in range(200):
                        if fragment in panel.status.text():
                            return
                        QTest.qWait(10)
                    self.fail(panel.status.text())

                with patch('workbench_submit.list_workbench_runs', return_value=history), \
                        patch('workbench_submit.run_status', side_effect=lambda _, rid: waiting if rid == source else finished), \
                        patch('batch_image.uncertain_review.review_uncertain', return_value=details) as review, \
                        patch('batch_image.uncertain_review.preview_uncertain_retry', return_value=preview) as prepare, \
                        patch('batch_image.uncertain_review.execute_uncertain_retry', return_value=finished) as send, \
                        patch.object(panel, 'gateway_config', return_value='gateway'), \
                        patch.object(QMessageBox, 'question', side_effect=[QMessageBox.StandardButton.No,
                                                                          QMessageBox.StandardButton.Yes]) as question:
                    panel.batch.addItem('测试', (root, {'selected': [{'id': 'review', 'path': 'review.png'}]}))
                    panel.run.setCurrentIndex(1)
                    panel.review_uncertain.click()
                    wait_for_text('仍待核查 1 项')
                    review.assert_called_once_with(root, source)
                    self.assertIn('本地没有足量回图', panel.details.toPlainText())
                    send.assert_not_called()

                    panel.tasks.selectRow(0)
                    panel.retry_uncertain.click()
                    wait_for_text('已取消重跑')
                    prepare.assert_called_once_with(root, source, ['review'], 'gateway')
                    self.assertIn('重复计费', question.call_args.args[2])
                    self.assertEqual(question.call_args.args[-1], QMessageBox.StandardButton.No)
                    send.assert_not_called()

                    history.append({'run_id': child, 'model': 'fixture', 'scheduler': {'source_run_id': source}})
                    panel.retry_uncertain.click()
                    wait_for_text('成功 1')
                    self.assertEqual(send.call_args.args, (root, preview, 'gateway'))
                    self.assertEqual(panel.run.currentData(), child)
                    self.assertIn(f'重跑自 {source[:8]}', panel.run.currentText())
            finally:
                window.close()
                app.processEvents()

    def test_resume_dialog_preserves_or_selects_concurrency(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QInputDialog, QMessageBox
        from workbench_ui import WorkbenchWindow
        from workbench_submit import build_submit

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            window = WorkbenchWindow(Path(directory), page_factories={'submit': build_submit})
            try:
                window.set_page('submit')
                panel = window.pages['submit'].submit
                panel.last = {'scheduler': {'concurrency': 1, 'limit': 24}}

                def choose(text):
                    def click():
                        dialog = app.activeModalWidget()
                        if isinstance(dialog, QMessageBox):
                            button = next((button for button in dialog.buttons() if button.text() == text), None)
                            if button is not None:
                                button.click()
                            else:
                                dialog.reject()

                    QTimer.singleShot(0, click)
                    return panel.choose_resume_concurrency()

                self.assertEqual(choose('沿用保护值'), (True, None))
                with patch.object(QInputDialog, 'getInt', return_value=(24, True)) as enter_number:
                    self.assertEqual(choose('指定恢复并发'), (True, 24))
                    self.assertEqual(enter_number.call_args.args[-3:], (24, 1, 24))
                with patch.object(QInputDialog, 'getInt', return_value=(24, False)):
                    self.assertEqual(choose('指定恢复并发'), (False, None))
            finally:
                window.close()

    def test_deselection_survives_navigation_refresh_and_batch_switch(self):
        from PySide6.QtCore import Qt
        from workbench_ui import WorkbenchWindow
        from workbench_submit import build_submit

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source, workspace = root / 'source', root / 'workspace'
            source.mkdir()
            for name in ('one', 'two'):
                Image.new('RGB', (3, 3)).save(source / f'{name}.png')
            for name in ('first', 'second'):
                create_candidate_snapshot(source, [{'id': item, 'path': f'{item}.png'} for item in ('one', 'two')],
                                          {'prompt': '冻结测试'}, workspace / 'batches' / name)
            window = WorkbenchWindow(workspace, page_factories={'submit': build_submit})
            try:
                window.set_page('submit')
                panel = window.pages['submit'].submit
                panel.batch.setCurrentIndex(panel.batch.findText('first'))
                self.assertEqual(panel.selected_ids(), ['one', 'two'])
                panel.tasks.item(panel.rows['two'], 0).setCheckState(Qt.CheckState.Unchecked)
                window.set_page('prepare')
                window.set_page('submit')
                self.assertEqual(panel.selected_ids(), ['one'])
                panel.reload.click()
                self.assertEqual(panel.selected_ids(), ['one'])
                panel.batch.setCurrentIndex(panel.batch.findText('second'))
                self.assertEqual(panel.selected_ids(), ['one', 'two'])
                panel.batch.setCurrentIndex(panel.batch.findText('first'))
                self.assertEqual(panel.selected_ids(), ['one'])
            finally:
                window.close()


class SubmissionTests(unittest.TestCase):
    def test_confirmation_revalidates_endpoint_and_sources_and_records_raw(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source, batch = root / 'source', root / 'batch'
            source.mkdir()
            image = Image.new('RGBA', (3, 3), (1, 2, 3, 128))
            image.save(source / 'original.png')
            create_candidate_snapshot(source, [{'id': 'one', 'path': 'original.png'}],
                                      {'prompt': '冻结测试', 'params': {'output_format': 'png'}}, batch)
            buffer = io.BytesIO()
            image.save(buffer, 'PNG')
            calls = []

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"data":[{"id":"test-model"}]}')

                def do_POST(self):
                    calls.append((self.path, self.rfile.read(int(self.headers['Content-Length']))))
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({'data': [{'b64_json': base64.b64encode(buffer.getvalue()).decode()}]}).encode())

            server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True).start()
            try:
                gateway = Gateway(f'http://127.0.0.1:{server.server_port}/v1', 'mock-key')
                catalog = gateway.discover()
                preview = preview_run(batch, ['one'], gateway.endpoint, catalog, 'test-model', 'transparent', 4)
                self.assertFalse((batch / 'runs').exists())
                self.assertTrue(preview['unknown'])
                self.assertFalse(preview['conflicts'])
                self.assertFalse(calls)
                different = Gateway(gateway.endpoint + '/different', 'mock-key')
                with self.assertRaisesRegex(ValueError, '网关'):
                    execute_run(batch, preview, different)
                status = execute_run(batch, preview, gateway)
                self.assertEqual(status['counts'], {'done': 1})
                run = status['run_id']
                self.assertEqual((batch / 'runs' / run / 'raw' / 'one' / '001.png').read_bytes(), buffer.getvalue())
                resources = scan_resources(batch)
                self.assertEqual(resources['by_kind']['raw']['count'], 1)
                self.assertEqual({Path(path).name for path in resources['items'][0]['owned_dirs']},
                                 {'raw', 'one'})
                self.assertEqual(run_status(batch, run)['counts'], {'done': 1})
                self.assertEqual(len(calls), 1)
                self.assertIn(b'transparent', calls[0][1])
            finally:
                server.shutdown()
                server.server_close()


if __name__ == '__main__':
    unittest.main()
