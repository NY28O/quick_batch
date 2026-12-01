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
