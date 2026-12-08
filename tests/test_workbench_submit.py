import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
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


def wait_for(app, condition, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return
        time.sleep(.005)
    raise AssertionError('等待工作台结果超时')


@unittest.skipIf(QApplication is None, '请安装桌面依赖')
class SubmitPageTests(unittest.TestCase):
    def test_batch_management_confirms_before_recycling_and_refreshes_selection(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QMessageBox, QPushButton, QTableWidget
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            batch = root / "batches" / "20240229-123456-a1b2c3d4"
            other = root / "batches" / "20240229-083456-a1b2c3d4"
            recycled = root / "trash"
            for path in (batch, other):
                create_candidate_snapshot(None, [{"id": "one", "group_kind": "text"}],
                                          {"name": "模板", "prompt": "prompt"}, path)
            window = WorkbenchWindow(root, page_factories={"submit": build_submit}, smoke=True)
            try:
                panel = window.pages["submit"].submit
                panel.refresh_batches()
                wait_for(app, lambda: panel.load_ready and not window._jobs)
                self.assertTrue(panel.manage_batch.isEnabled())
                panel.manage_batch.click()
                table = panel.batch_manager.findChild(QTableWidget)
                self.assertEqual(table.rowCount(), 2)
                table.item(0, 0).setCheckState(Qt.CheckState.Checked)
                table.item(1, 0).setCheckState(Qt.CheckState.Checked)
                delete = next(btn for btn in panel.batch_manager.findChildren(QPushButton) if btn.text() == "删除选中")
                with patch("workbench_submit.QMessageBox.question", return_value=QMessageBox.StandardButton.No):
                    delete.click()
                self.assertTrue(batch.is_dir())
                self.assertTrue(other.is_dir())

                def move(path):
                    (recycled / path.name).parent.mkdir(exist_ok=True)
                    path.rename(recycled / path.name)
                    return True

                with patch("workbench_submit.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes), \
                        patch("workbench_submit.move_batch_to_trash", side_effect=move):
                    delete.click()
                    wait_for(app, lambda: not panel.busy and not panel.loading and not window._jobs)
                self.assertFalse(batch.exists())
                self.assertFalse(other.exists())
                self.assertTrue((recycled / batch.name / "candidate.json").is_file())
                self.assertIsNone(panel.batch.currentData())
                self.assertFalse(panel.manage_batch.isEnabled())
            finally:
                window.close()

    def test_batch_dropdown_has_delete_per_batch_without_switching_selection(self):
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QPushButton
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            window = WorkbenchWindow(root, page_factories={"submit": build_submit}, smoke=True)
            try:
                window.set_page("submit")
                window.show()
                panel = window.pages["submit"].submit
                jobs = {"selected": []}
                panel.batch.addItem("目前批次", (root / "first", jobs))
                panel.batch.addItem("另一个批次", (root / "second", jobs))
                panel.batch.showPopup()
                self.assertTrue(panel.batch.rows_popup.isVisible())
                deletes = panel.batch.rows_popup.findChildren(QPushButton)
                self.assertEqual([button.text() for button in deletes], ["删除", "删除"])
                with patch("workbench_submit.QMessageBox.question", return_value=0) as confirm:
                    deletes[1].click()
                self.assertEqual(panel.batch.currentText(), "目前批次")
                self.assertIn("另一个批次", confirm.call_args.args[2])
                panel.batch.showPopup()
                rows = panel.batch.popup_rows
                QTest.mouseClick(rows.viewport(), Qt.MouseButton.LeftButton,
                                 pos=rows.visualItemRect(rows.item(1)).topLeft() + QPoint(20, 12))
                self.assertEqual(panel.batch.currentText(), "另一个批次")
            finally:
                window.close()

    def test_batch_management_does_not_crop_the_controls_at_minimum_window_width(self):
        from PySide6.QtWidgets import QScrollArea
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            window = WorkbenchWindow(Path(folder), page_factories={"submit": build_submit}, smoke=True)
            try:
                window.set_page("submit")
                window.resize(840, 600)
                window.show()
                c = window.pages["submit"].submit
                panel = c.page.findChild(QScrollArea)
                app.processEvents()
                self.assertLessEqual(c.controls.geometry().right(), panel.viewport().width() - 1)
            finally:
                window.close()

    def test_shared_input_cell_identifies_both_images_and_searches_the_reference(self):
        from workbench_submit import REFERENCE, build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            window = WorkbenchWindow(root, page_factories={"submit": build_submit}, smoke=True)
            try:
                reference = str(root / "暖色样式.png")
                panel = window.pages["submit"].submit
                panel.batch.addItem("测试", (root, {"selected": [
                    {"id": "a", "path": "原图.png", "group_kind": "shared", "reference_path": reference},
                    {"id": "b", "path": "other.png"},
                ]}))
                item = panel.tasks.item(panel.rows["a"], REFERENCE)
                self.assertIn("暖色样式.png", item.text())
                self.assertIn("原图：原图.png", item.toolTip())
                self.assertIn("共用参考图：" + reference, item.toolTip())
                panel.search.setText("暖色样式")
                self.assertFalse(panel.tasks.isRowHidden(panel.rows["a"]))
                self.assertTrue(panel.tasks.isRowHidden(panel.rows["b"]))
                app.processEvents()
            finally:
                window.close()

    def test_initial_loading_keeps_navigation_and_send_safe_and_discards_stale_results(self):
        from batch_image.capabilities import Catalog
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            window = WorkbenchWindow(root, page_factories={'submit': build_submit}, smoke=True)
            panel = window.pages['submit'].submit
            old_started, old_release = threading.Event(), threading.Event()
            paths = [root / 'first', root / 'second']
            jobs = [{'id': f'image-{index}', 'path': f'{index}.png'} for index in range(198)]
            panel.gateway = Gateway('http://127.0.0.1:1/v1', 'test')
            panel.catalog = Catalog({'fixture': {}})
            panel.model.addItem('fixture')

            def read(_):
                if threading.current_thread() is threading.main_thread():
                    self.fail('批次索引不应在界面线程读取')
                if not old_started.is_set():
                    old_started.set()
                    old_release.wait(3)
                    return [(paths[0], {'selected': jobs}, '旧结果', '测试')]
                return [(paths[1], {'selected': jobs}, '新结果', '测试')]

            try:
                with patch('workbench_submit.list_batch_choices', side_effect=read), \
                        patch.object(panel, 'discover'), patch('workbench_submit.preview_run') as send:
                    panel.refresh_batches()
                    self.assertTrue(old_started.wait(1))
                    self.assertFalse(panel.send.isEnabled())
                    panel.preview(True)
                    send.assert_not_called()
                    panel.page.on_leave()
                    panel.refresh_batches()
                    wait_for(app, lambda: len(panel.rows) == 198 and not panel.loading)
                    self.assertEqual(panel.batch.currentData()[0], paths[1])
                    old_release.set()
                    wait_for(app, lambda: not window._jobs)
                    self.assertEqual(panel.batch.currentData()[0], paths[1])
            finally:
                old_release.set()
                wait_for(app, lambda: not window._jobs)
                window.close()

    def test_filtered_selection_preserves_hidden_checks_and_warns_in_preview(self):
        from PySide6.QtCore import Qt
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            window = WorkbenchWindow(root, page_factories={'submit': build_submit}, smoke=True)
            try:
                panel = window.pages['submit'].submit
                with patch.object(panel, 'discover'):
                    panel.batch.addItem('混合批次', (root, {'selected': [
                        {'id': 'ref', 'name': '落地灯', 'path': 'lamp.png', 'group_kind': 'shared',
                         'group_id': 'ref', 'group_name': '照明'},
                        {'id': 'gen', 'name': '空客厅', 'path': None, 'group_kind': 'text',
                         'group_id': 'gen', 'group_name': '客厅'}]}))
                panel.search.setText('落地灯')
                self.assertTrue(panel.tasks.isRowHidden(panel.rows['gen']))
                self.assertEqual(panel.hidden_selected_count(), 1)
                panel.mark_tasks(Qt.CheckState.Unchecked)
                self.assertEqual(panel.selected_ids(), ['gen'])
                panel.mark_tasks(Qt.CheckState.Checked)
                self.assertEqual(panel.selected_ids(), ['ref', 'gen'])
                self.assertIn('隐藏', panel.selection_note.text())
            finally:
                window.close()

    def test_clicking_task_and_review_names_toggles_existing_checks(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from workbench_submit import CHECK, STATUS, TASK, build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            window = WorkbenchWindow(root, page_factories={'submit': build_submit}, smoke=True)
            try:
                window.show()
                window.set_page('submit')
                c = window.pages['submit'].submit
                c.batch.addItem('测试', (root, {'selected': [{'id': 'a'}, {'id': 'b'}]}))
                c.show_row({'id': 'a', 'state': 'uncertain', 'reason': 'no_confirmed_response'})
                c.set_review_rows([{'id': 'a', 'state': 'uncertain', 'manual_retryable': True}], source=(root, 'a'))
                app.processEvents()

                def click(table, row, col):
                    cell = table.visualItemRect(table.item(row, col))
                    QTest.mouseClick(table.viewport(), Qt.MouseButton.LeftButton, pos=cell.center())

                click(c.tasks, 0, TASK)
                self.assertEqual(c.selected_ids(), ['b'])
                click(c.tasks, 0, STATUS)
                self.assertEqual(c.selected_ids(), ['b'])
                self.assertEqual(c.expanded_task, 'a')
                click(c.tasks, c.rows['a'], CHECK)
                self.assertEqual(c.selected_ids(), ['a', 'b'])
                click(c.review_table, 0, 1)
                self.assertEqual(c.checked_review_ids(), ['a'])
                c.review_table.setCurrentCell(0, 1)
                QTest.keyClick(c.review_table, Qt.Key.Key_Space)
                self.assertEqual(c.checked_review_ids(), [])
            finally:
                window.close()

    def test_historical_rows_are_checkable_but_excluded_from_new_send(self):
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        from batch_image.capabilities import Catalog
        from batch_image.submission import WorkbenchRun
        from batch_image.workbench import create_run_snapshot
        from workbench_submit import CHECK, STATUS, TASK, build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            batch = root / 'batches' / '20261208-153100-00112233'
            candidate = create_candidate_snapshot(None, [
                {'id': 'archaeology', 'group_kind': 'text'},
                {'id': 'fresh', 'group_kind': 'text'},
            ], {'name': '测试', 'prompt': '资料'}, batch)
            run_id = create_run_snapshot(batch, ['archaeology'], 'fixture', 'default', {})['run_id']
            run = WorkbenchRun(batch, run_id)
            run.init({'batch_dir': str(run.folder), 'requests': [{'id': 'archaeology'}]})
            window = WorkbenchWindow(root, page_factories={'submit': build_submit}, smoke=True)
            try:
                window.set_page('submit')
                window.show()
                c = window.pages['submit'].submit
                c.batch.addItem('测试', (batch, candidate))
                c.gateway = Gateway('http://127.0.0.1:1/v1', 'test')
                c.catalog = Catalog({'fixture': {}})
                c.model.addItem('fixture')
                app.processEvents()
                row = c.rows['archaeology']
                marker = c.tasks.item(row, CHECK)
                self.assertEqual(c.tasks.item(row, STATUS).text(), '已有运行')
                self.assertEqual(marker.checkState(), Qt.CheckState.Unchecked)

                def click_task(task, column):
                    cell = c.tasks.visualItemRect(c.tasks.item(c.rows[task], column))
                    QTest.mouseClick(c.tasks.viewport(), Qt.MouseButton.LeftButton, pos=cell.center())

                click_task('archaeology', CHECK)
                self.assertEqual(marker.checkState(), Qt.CheckState.Checked)
                self.assertIn('已勾选 2 项', c.selection_note.text())
                self.assertIn('历史 1 项', c.selection_note.text())
                self.assertEqual(c.selected_ids(), ['fresh'])
                click_task('archaeology', TASK)
                self.assertEqual(marker.checkState(), Qt.CheckState.Unchecked)

                c.search.setText('archaeology')
                header = c.tasks.horizontalHeader()
                at = QPoint(header.sectionViewportPosition(CHECK) + header.sectionSize(CHECK) // 2,
                            header.height() // 2)
                QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=at)
                self.assertEqual(marker.checkState(), Qt.CheckState.Checked)
                c.select_batch()
                self.assertEqual(c.tasks.item(c.rows['archaeology'], CHECK).checkState(), Qt.CheckState.Checked)
                self.assertEqual(c.selected_ids(), ['fresh'])
                with patch.object(c, 'confirm_send', return_value=False) as confirm:
                    c.send.click()
                    self.assertEqual(confirm.call_args.args[0]['selected_ids'], ['fresh'])
                c.search.clear()
                click_task('fresh', CHECK)
                self.assertFalse(c.send.isEnabled())
                self.assertEqual(c.selected_ids(), [])
            finally:
                window.close()

    def test_pause_button_is_available_next_to_send_while_the_history_popup_is_locked(self):
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            window = WorkbenchWindow(Path(folder), page_factories={'submit': build_submit}, smoke=True)
            try:
                window.show()
                window.set_page('submit')
                c = window.pages['submit'].submit
                stop = threading.Event()
                c.busy, c.stop = True, stop
                c.update_buttons()
                self.assertFalse(c.history_button.isEnabled())
                footer_pause, = [b for b in c.send.parentWidget().findChildren(type(c.send))
                                 if b.text() == '暂停' and b.isVisible() and b.isEnabled()]
                footer_pause.click()
                self.assertTrue(stop.is_set())
                self.assertFalse(footer_pause.isEnabled())
            finally:
                window.close()

    def test_live_uncertain_classification_preserves_checks_and_requeues_only_safe_items(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            window = WorkbenchWindow(root, page_factories={'submit': build_submit}, smoke=True)
            try:
                window.set_page('submit')
                window.show()
                c = window.pages['submit'].submit
                c.batch.addItem('测试', (root, {'selected': [{'id': 'a'}, {'id': 'b'}]}))
                c.busy, c.stop = True, threading.Event()
                c.retry_inbox._open('run')
                for item in [{'id': 'a', 'state': 'uncertain', 'reason': 'rate_limited',
                              'http_status': 429, 'rate_limit_explicit': True, 'retry_eligible': True},
                             {'id': 'b', 'state': 'uncertain', 'reason': 'no_confirmed_response'}]:
                    c.events.put({'run_id': 'run', 'type': 'completed', 'state': item})
                c.drain_events()
                self.assertEqual(c.review_table.rowCount(), 2)
                for row in range(c.review_table.rowCount()):
                    cell = c.review_table.visualItemRect(c.review_table.item(row, 1))
                    QTest.mouseClick(c.review_table.viewport(), Qt.MouseButton.LeftButton, pos=cell.center())
                self.assertCountEqual(c.checked_review_ids(), ['a', 'b'])
                c.requeue_selected.click()
                self.assertEqual(c.retry_inbox._read()[2], [('a',)])
                c.events.put({'run_id': 'run', 'type': 'retry_queued',
                              'state': {'id': 'a', 'state': 'retry_pending'}})
                c.drain_events()
                self.assertEqual(c.task_states['a'], 'retry_pending')
                self.assertEqual(c.checked_review_ids(), ['b'])
            finally:
                window.close()

    def test_codex_refresh_selects_configured_model_without_guessing_if_missing(self):
        from types import SimpleNamespace
        from batch_image.capabilities import Catalog
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            window = WorkbenchWindow(Path(folder), page_factories={'submit': build_submit}, smoke=True)
            try:
                c = window.pages['submit'].submit
                c.model.addItems(['gpt-image-other', 'gpt-image-current'])
                c.model.setCurrentIndex(0)
                result = Catalog({'gpt-image-other': {}, 'gpt-image-current': {}}, source='codex_plus_plus')
                selected = SimpleNamespace(**{**vars(result),
                                           'image_selection': ('official', 'OpenAI Official', 'gpt-image-current')})
                with patch('workbench_submit.load_codex_gateway_config',
                                                      return_value=('http://127.0.0.1:52321/gw/codex/v1', 'test')), \
                        patch.object(Gateway, 'discover', return_value=selected):
                    c.endpoint.clear()
                    c.discover()
                    wait_for(app, lambda: not c.busy)
                    self.assertEqual(c.settings()[0], 'gpt-image-current')
                    self.assertIn('OpenAI Official', c.model.currentText())
                with patch('workbench_submit.load_codex_gateway_config',
                           return_value=('http://127.0.0.1:52321/gw/codex/v1', 'test')), \
                        patch.object(Gateway, 'discover', return_value=Catalog(
                            {'gpt-image-other': {}}, source='codex_plus_plus')):
                    c.discover()
                    wait_for(app, lambda: not c.busy)
                    self.assertEqual(c.model.currentIndex(), -1)
            finally:
                window.close()

    def test_preview_never_sends_until_confirmed_and_unknown_needs_no_pilot(self):
        from batch_image.capabilities import Catalog
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            window = WorkbenchWindow(root, page_factories={'submit': build_submit}, smoke=True)
            try:
                panel = window.pages['submit'].submit
                with patch.object(panel, 'discover'):
                    panel.batch.addItem('测试', (root, {'selected': [{'id': 'one', 'path': 'one.png'}]}))
                panel.gateway = Gateway('http://127.0.0.1:1/v1', 'test')
                panel.catalog = Catalog({'fixture': {}})
                panel.model.addItem('fixture')
                result = {'endpoint': panel.gateway.endpoint, 'checks': [], 'unknown': ['size'],
                          'conflicts': [], 'task_count': 1, 'expected_images': 1,
                          'probe_required_ids': ['one'], 'initial_concurrency': 1, 'max_concurrency': 1,
                          'groups': [{'id': 'one', 'name': '逐张改图', 'request_count': 1, 'expected_images': 1}]}
                with patch('workbench_submit.preview_run', return_value=result) as calculate, \
                        patch.object(panel, 'confirm_send', side_effect=[False, True]) as confirm, \
                        patch.object(panel, 'busy_job') as send:
                    panel.preview(False)
                    confirm.assert_not_called()
                    send.assert_not_called()
                    panel.preview(True)
                    confirm.assert_called_once()
                    send.assert_not_called()
                    self.assertIs(calculate.call_args.kwargs['require_pilot'], False)
                    panel.preview(True)
                    send.assert_called_once()
                    result['conflicts'] = ['size']
                    confirm.side_effect = None
                    confirm.return_value = True
                    panel.preview(True)
                    self.assertEqual(send.call_count, 1)
            finally:
                window.close()

    def test_switching_batch_does_not_forward_configured_environment_key_to_history_address(self):
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
                'BATCH_IMAGE_BASE_URL': 'https://trusted.example/v1', 'BATCH_IMAGE_API_KEY': 'fixture'}):
            root = Path(folder)
            window = WorkbenchWindow(root, page_factories={'submit': build_submit})
            try:
                panel = window.pages['submit'].submit
                history = [{'run_id': 'a' * 32, 'model': 'fixture',
                            'scheduler': {'endpoint': 'https://other.example/v1'}}]
                with patch('workbench_submit.list_workbench_runs', return_value=history), \
                        patch('workbench_submit.Gateway.discover') as discover:
                    panel.batch.addItem('旧批次', (root, {'selected': []}))
                    wait_for(app, lambda: not panel.loading and not window._jobs)
                    self.assertEqual(panel.endpoint.text(), 'https://other.example/v1')
                    self.assertFalse(panel.busy)
                    discover.assert_not_called()
            finally:
                window.close()

    def test_returning_after_history_cancel_applies_new_batch_gateway_before_send(self):
        from batch_image.capabilities import Catalog
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
                'BATCH_IMAGE_BASE_URL': 'https://old.example/v1', 'BATCH_IMAGE_API_KEY': 'fixture'}):
            root = Path(folder)
            first, second = root / 'first', root / 'second'
            jobs = [{'id': 'one', 'path': 'one.png'}]
            choices = [(first, {'selected': jobs}, '旧批次', '测试'), (second, {'selected': jobs}, '新批次', '测试')]
            history = [{'run_id': 'a' * 32, 'model': 'fixture',
                        'scheduler': {'endpoint': 'https://new.example/v1'}}]
            started, release = threading.Event(), threading.Event()
            window = WorkbenchWindow(root, page_factories={'submit': build_submit})
            panel = window.pages['submit'].submit

            def read(path, _run_id=None):
                if path == first:
                    return [], set(), None
                if not started.is_set():
                    started.set()
                    release.wait(3)
                return history, set(), None

            try:
                with patch('workbench_submit.list_batch_choices', return_value=choices), \
                        patch.object(panel, 'read_history', side_effect=read), \
                        patch('workbench_submit.Gateway.discover', return_value=Catalog({'fixture': {}})) as discover:
                    window.set_page('submit')
                    wait_for(app, lambda: panel.send.isEnabled())
                    panel.batch.setCurrentIndex(1)
                    self.assertTrue(started.wait(1))
                    self.assertFalse(panel.send.isEnabled())
                    window.set_page('prepare')
                    window.set_page('submit')
                    wait_for(app, lambda: panel.load_ready and not panel.loading)
                    release.set()
                    wait_for(app, lambda: not window._jobs)
                    self.assertEqual(panel.endpoint.text(), 'https://new.example/v1')
                    self.assertFalse(panel.send.isEnabled())
                    discover.assert_called_once()
            finally:
                release.set()
                wait_for(app, lambda: not window._jobs)
                window.close()

    def test_opening_row_details_does_not_change_task_selection(self):
        from workbench_submit import DETAIL, build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            window = WorkbenchWindow(root, page_factories={'submit': build_submit}, smoke=True)
            try:
                panel = window.pages['submit'].submit
                panel.batch.addItem('测试', (root, {'selected': [
                    {'id': 'a', 'name': '落地灯', 'path': 'a.png'}, {'id': 'b', 'path': 'b.png'}]}))
                panel.show_row({'id': 'a', 'state': 'uncertain', 'reason': 'no_confirmed_response'})
                panel.show_task_detail(panel.rows['a'], DETAIL)
                self.assertEqual(panel.tasks.rowCount(), 3)
                details = panel.tasks.cellWidget(panel.rows['a'] + 1, 0)
                self.assertIn('未收到可确认的响应', details.toPlainText())
                self.assertEqual(panel.selected_ids(), ['a', 'b'])
                panel.search.setText('b.png')
                self.assertEqual(panel.tasks.rowCount(), 2)
                self.assertEqual(panel.selected_ids(), ['a', 'b'])
            finally:
                window.close()

    def test_first_send_keeps_creation_title_order_and_selection(self):
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            first, second = root / 'batches' / 'a', root / 'batches' / 'b'
            for batch, stamp in ((first, '2026-04-03 14:05:09'), (second, '2026-04-03 14:05:19')):
                candidate = create_candidate_snapshot(
                    None, [{'id': 'gen', 'path': None, 'group_kind': 'text'}],
                    {'name': '温暖家居', 'prompt': '模拟纯文生图'}, batch,
                )
                candidate['created_local'] = stamp
                (batch / 'candidate.json').write_text(json.dumps(candidate), encoding='utf-8')
            window = WorkbenchWindow(root, page_factories={'submit': build_submit}, smoke=True)
            try:
                panel = window.pages['submit'].submit
                panel.refresh_batches()
                wait_for(app, lambda: panel.load_ready and not panel.loading)
                self.assertEqual(panel.batch.currentData()[0], second)
                panel.batch.setCurrentIndex(1)
                self.assertEqual(panel.batch.currentData()[0], first)
                self.assertEqual(panel.batch.currentText(), '温暖家居 · 2026-04-03 14:05:09')
                (first / 'first-send.json').write_text(
                    json.dumps({'at': 100, 'local_date': '1970-01-01'}), encoding='utf-8')
                run_id = 'a' * 32
                status = {'run_id': run_id, 'counts': {'done': 1}, 'requests': []}
                with patch('workbench_submit.list_workbench_runs', return_value=[
                        {'run_id': run_id, 'model': 'fixture'}]), \
                        patch('workbench_submit.run_status', return_value=status):
                    panel.run_finished(status)
                self.assertEqual(panel.batch.currentData()[0], first)
                self.assertEqual(panel.batch.currentIndex(), 1)
                self.assertEqual(panel.batch.currentText(), '温暖家居 · 2026-04-03 14:05:09')
                self.assertEqual(panel.run.currentData(), run_id)
            finally:
                window.close()

    def test_switching_models_preserves_compatible_values_and_surfaces_conflicts(self):
        from batch_image.capabilities import Catalog
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            window = WorkbenchWindow(Path(directory).resolve(), page_factories={"submit": build_submit})
            try:
                controller = window.pages["submit"].submit
                controller.catalog = Catalog({
                    "first": {"capabilities": {"size": ["1024x1024"], "output_format": ["png", "jpeg"],
                                               "background": ["transparent"], "transparent_formats": ["png"]}},
                    "second": {"capabilities": {"operations": {"enum": ["generate"]},
                                                "size": ["1024x1024", "768x1024"],
                                                "output_format": ["jpeg"], "background": ["auto"]}},
                    "unknown": {},
                })
                for model in controller.catalog.models:
                    controller.model.addItem(model)
                size = controller.parameters["size"]
                size.setCurrentIndex(size.findData("1024x1024"))
                fmt = controller.parameters["output_format"]
                fmt.setCurrentIndex(fmt.findData("png"))
                controller.background.setChecked(True)
                self.assertEqual(fmt.findData("jpeg"), -1)
                controller.model.setCurrentText("second")
                self.assertEqual(size.currentData(), "1024x1024")
                self.assertIn("不兼容", fmt.currentText())
                self.assertTrue(controller.background.isChecked())
                self.assertIn("不支持", controller.background.text())
                self.assertIn("不支持原图编辑", controller.capability_note.text())
                controller.model.setCurrentText("unknown")
                self.assertEqual(size.findData("768x1024"), -1)
                self.assertIn("未验证", controller.capability_note.text())
            finally:
                window.close()
                app.processEvents()

    def test_refresh_autofills_and_reloads_codex_gateway(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QLineEdit
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        requests = []

        def wait_for_job(window):
            deadline = time.monotonic() + 3
            while window._jobs and time.monotonic() < deadline:
                QTest.qWait(10)
            return not window._jobs

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get('Authorization')))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"data":[{"id":"chat-only"}]}')

            def log_message(self, *_):
                pass

        with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            root = Path(folder)
            config = root / '.codex-session-delete' / 'gateway.json'
            config.parent.mkdir()
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
            thread.start()
            with patch.dict(os.environ, {'BATCH_IMAGE_BASE_URL': '', 'BATCH_IMAGE_API_KEY': ''}), \
                    patch('pathlib.Path.home', return_value=root):
                window = WorkbenchWindow(root, page_factories={'submit': build_submit}, smoke=True)
                try:
                    window.set_page('submit')
                    c = window.pages['submit'].submit
                    for suffix in ('first', 'updated'):
                        token, model = f'fixture-{suffix}', f'gpt-image-{suffix}'
                        config.write_text(json.dumps({
                            'bindings': {'codex': {'enabled': True, 'token': token,
                                                   'restore': {'appliedPort': server.server_port}}},
                            'providers': [{'enabled': True, 'relay': {'id': 'test', 'modelList': f'{model} chat-only'}}],
                        }), encoding='utf-8')
                        c.fetch.click()
                        self.assertEqual(c.endpoint.text(), f'http://127.0.0.1:{server.server_port}/gw/codex/v1')
                        self.assertEqual(c.key.text(), token)
                        self.assertEqual(c.key.echoMode(), QLineEdit.EchoMode.Password)
                        self.assertTrue(wait_for_job(window))
                        self.assertEqual([c.model.itemText(i) for i in range(c.model.count())], [model])
                        self.assertEqual(requests[-1], ('/gw/codex/v1/models', f'Bearer {token}'))

                    QTest.keyClick(c.key, Qt.Key.Key_End)
                    QTest.keyClick(c.key, Qt.Key.Key_Backspace)
                    self.assertEqual(c.key.text(), 'fixture-updated')
                    c.endpoint.setText(f'http://127.0.0.1:{server.server_port}/v1')
                    self.assertEqual(c.key.text(), '')
                    QTest.keyClicks(c.key, 'manual-key')
                    c.fetch.click()
                    self.assertTrue(wait_for_job(window))
                    self.assertEqual(c.model.currentText(), 'chat-only')
                    self.assertEqual(requests[-1], ('/v1/models', 'Bearer manual-key'))
                finally:
                    wait_for_job(window)
                    window.close()
                    server.shutdown()
                    thread.join()

    def test_refresh_explains_unusable_codex_config_without_requesting_models(self):
        from workbench_submit import build_submit
        from workbench_ui import WorkbenchWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict(os.environ, {'BATCH_IMAGE_BASE_URL': '', 'BATCH_IMAGE_API_KEY': ''}):
            root = Path(folder)
            config = root / '.codex-session-delete' / 'gateway.json'
            config.parent.mkdir()
            window = WorkbenchWindow(root, page_factories={'submit': build_submit}, smoke=True)
            try:
                c = window.pages['submit'].submit
                with patch('pathlib.Path.home', return_value=root):
                    for content, expected in ((None, '未找到'), ('{', '格式无效'),
                                              ('{"bindings":{"codex":{"enabled":false}}}', '未启用网关模式')):
                        with self.subTest(expected=expected):
                            if content is not None:
                                config.write_text(content, encoding='utf-8')
                            c.fetch.click()
                            self.assertFalse(c.busy)
                            self.assertIn(expected, c.status.text())
                            self.assertEqual(c.model.count(), 0)
            finally:
                window.close()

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

    def test_manual_retry_uses_only_checked_review_rows(self):
        from PySide6.QtCore import Qt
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
                    c.set_review_rows([{'id': 'ok', 'state': 'done'}, {'id': 'review', 'state': 'uncertain'},
                                       {'id': 'other', 'state': 'failed', 'manual_retryable': False}],
                                      source=(root, 'r' * 32))
                    self.assertEqual(c.review_table.rowCount(), 2)
                    self.assertIs(c.review_table.item(0, 0).checkState(), Qt.CheckState.Unchecked)
                    c.tasks.selectRow(1)
                    self.assertFalse(c.retry_uncertain.isEnabled())
                    c.review_table.item(1, 0).setCheckState(Qt.CheckState.Checked)
                    self.assertFalse(c.retry_uncertain.isEnabled())
                    c.review_table.item(0, 0).setCheckState(Qt.CheckState.Checked)
                    self.assertTrue(c.retry_uncertain.isEnabled())
                    self.assertEqual(c.selected_uncertain_ids(), ['review'])
            finally:
                window.close()

    def test_review_button_checks_locally_and_retry_requires_confirmation(self):
        from PySide6.QtCore import Qt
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

                    panel.review_table.item(0, 0).setCheckState(Qt.CheckState.Checked)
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
            def select(panel, folder):
                for index in range(panel.batch.count()):
                    if (entry := panel.batch.itemData(index)) and entry[0].name == folder:
                        panel.batch.setCurrentIndex(index)
                        return
                self.fail(f'缺少批次：{folder}')
            try:
                panel = window.pages['submit'].submit
                with patch.object(panel, 'discover'):
                    window.set_page('submit')
                    wait_for(app, lambda: panel.batch.count() == 2 and not panel.loading)
                    select(panel, 'first')
                    wait_for(app, lambda: not panel.loading)
                    self.assertEqual(panel.selected_ids(), ['one', 'two'])
                    panel.tasks.item(panel.rows['two'], 0).setCheckState(Qt.CheckState.Unchecked)
                    window.set_page('prepare')
                    window.set_page('submit')
                    wait_for(app, lambda: panel.load_ready and not panel.loading)
                    self.assertEqual(panel.selected_ids(), ['one'])
                    panel.reload.click()
                    wait_for(app, lambda: not panel.loading)
                    self.assertEqual(panel.selected_ids(), ['one'])
                    select(panel, 'second')
                    wait_for(app, lambda: not panel.loading)
                    self.assertEqual(panel.selected_ids(), ['one', 'two'])
                    select(panel, 'first')
                    wait_for(app, lambda: not panel.loading)
                    self.assertEqual(panel.selected_ids(), ['one'])
            finally:
                panel.cancel_thumbnails()
                wait_for(app, lambda: not window._jobs)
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
                # 已冻结的 PNG 参数可被本次提交设置清除，以使用网关默认格式。
                settings = {'output_format': None, 'quality': 'high', 'n': 1}
                preview = preview_run(batch, ['one'], gateway.endpoint, catalog, 'test-model', 'transparent', 4,
                                      run_params=settings)
                self.assertEqual(preview['effective_parameters'], [{'quality': 'high', 'n': 1}])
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
                self.assertIn(b'name="quality"\r\n\r\nhigh\r\n', calls[0][1])
                self.assertNotIn(b'name="output_format"', calls[0][1])
                from batch_image.workbench import load_run_snapshot
                self.assertEqual(load_run_snapshot(batch, run)['run_params'], settings)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == '__main__':
    unittest.main()
