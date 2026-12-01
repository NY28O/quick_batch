"""检测批次回图、恢复所选图片，并把恢复稿交给另保存区域。"""

from collections import defaultdict
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (QCheckBox, QComboBox, QHBoxLayout, QHeaderView, QLabel, QMenu, QPushButton,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from batch_image.restore_run import compare_run, detect_batch, list_run_images, restore_run
from batch_image.workbench import list_workbench_batches, list_workbench_runs


def build_restore(window, page):
    panel = QWidget()
    panel.setObjectName("restorePanel")
    page.content.addWidget(panel, 1)
    content = QVBoxLayout(panel)
    content.setContentsMargins(0, 0, 0, 0)

    heading = QHBoxLayout()
    title = QLabel("图片恢复")
    title.setObjectName("paneTitle")
    report = QPushButton("技术报告")
    report.setObjectName("quietAction")
    reports = QMenu(report)
    report.setMenu(reports)
    heading.addWidget(title, 1)
    heading.addWidget(report)
    content.addLayout(heading)

    choices = QHBoxLayout()
    batches, runs = QComboBox(), QComboBox()
    batches.setAccessibleName("候选批次")
    runs.setAccessibleName("提交运行")
    refresh = QPushButton("刷新")
    scan = QPushButton("检测本批次")
    for label, control in (("候选批次", batches), ("提交运行", runs)):
        choices.addWidget(QLabel(label))
        choices.addWidget(control, 1)
    choices.addWidget(refresh)
    choices.addWidget(scan)
    content.addLayout(choices)

    tree = QTreeWidget()
    tree.setAccessibleName("模型回图与检测结果")
    tree.setRootIsDecorated(False)
    tree.setAlternatingRowColors(True)
    tree.setHeaderLabels(("模型回图", "检测结果"))
    tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
    content.addWidget(tree, 1)

    actions = QHBoxLayout()
    pick_all = QPushButton("全选")
    clear = QPushButton("清空已选")
    note = QLabel("选择批次后检查或恢复回图。")
    note.setTextFormat(Qt.TextFormat.PlainText)
    note.setWordWrap(True)
    compare = QPushButton("并排对照")
    dark = QCheckBox("深色底")
    restore = QPushButton("恢复所选图片")
    restore.setObjectName("primary")
    for action in (pick_all, clear, note, dark, compare, restore):
        actions.addWidget(action, 1 if action is note else 0)
    content.addLayout(actions)

    busy = False
    shown_ids = []
    run_labels = {}
    last_save_batch = object()
    picks = {}
    role = Qt.ItemDataRole.UserRole

    def selected():
        return [tree.topLevelItem(i).data(0, role) for i in range(tree.topLevelItemCount())
                if tree.topLevelItem(i).checkState(0) == Qt.CheckState.Checked]

    def report_paths():
        batch = batches.currentData()
        if batch is None:
            return []
        batch = Path(batch)
        run_ids = [runs.currentData()] if runs.currentData() else shown_ids
        paths = [("本批次检测报告", batch / "detection-report.json")]
        paths.extend((f"恢复报告 · {run_labels[run_id]}", batch / "runs" / run_id / "restore-report.json")
                     for run_id in run_ids)
        return [(title, path) for title, path in paths if path.is_file()]

    def sync():
        has_selection = bool(selected())
        has_rows = any(tree.topLevelItem(i).flags() & Qt.ItemFlag.ItemIsUserCheckable
                       for i in range(tree.topLevelItemCount()))
        for button in (restore, compare, clear):
            button.setEnabled(not busy and has_selection)
        for control in (batches, runs, refresh, tree, dark):
            control.setEnabled(not busy)
        pick_all.setEnabled(not busy and has_rows)
        scan.setEnabled(not busy and bool(shown_ids))
        report.setEnabled(not busy and bool(report_paths()))

    def update_note(text=None):
        note.setText(text if text is not None else f"已选 {len(selected())} 张")

    def show_images(rows):
        tree.blockSignals(True)
        tree.clear()
        batch = batches.currentData()
        all_runs = runs.currentData() is None and len(shown_ids) > 1
        for run_id, row in rows:
            available = row["selected"]
            state = row.get("detection_status", "pending")
            if not available:
                state = "missing"
            label, color = {
                "passed": ("通过", "#a4dbb9"),
                "anomaly": ("技术告警", "#efc982"),
                "missing": ("回图不可用", "#adb0be"),
            }.get(state, ("未检测", "#adb0be"))
            raw = row.get("raw_path")
            display = row["source_name"]
            if raw:
                display += f" / {Path(raw).name}"
            if all_runs:
                display += f"  ·  {run_id[:8]}"
            item = QTreeWidgetItem(tree, (display, label))
            key = (run_id, row["id"])
            item.setData(0, role, key)
            item.setToolTip(0, raw or display)
            item.setForeground(1, QColor(color))
            if available:
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(0, Qt.CheckState.Checked if picks.get((batch, *key), True)
                                   else Qt.CheckState.Unchecked)
            else:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
        tree.blockSignals(False)

    def selected_runs():
        run = runs.currentData()
        return [run] if run else list(shown_ids)

    def read_rows(batch, run_ids, stop):
        rows, failures = [], []
        for run in run_ids:
            if stop.is_set():
                break
            try:
                rows.extend((run, row) for row in list_run_images(batch, run))
            except (OSError, ValueError) as exc:
                failures.append(f"{run[:8]}：{exc}")
        return rows, failures

    def show_result(result, message=None):
        rows, failures = result
        show_images(rows)
        if failures:
            warning = f"{len(failures)} 次运行无法读取"
            update_note(f"{message} · {warning}" if message else f"{warning} · {failures[0]}")
        else:
            update_note(message)

    def run_job(worker, success, message):
        nonlocal busy
        busy = True
        sync()
        update_note(message)

        def failed(reason):
            nonlocal busy
            busy = False
            update_note(reason)
            sync()

        def done(value):
            nonlocal busy
            busy = False
            success(value)
            sync()

        window.run_job(worker, done, failed)

    def load_images():
        tree.clear()
        batch, ids = batches.currentData(), selected_runs()
        if batch is None or not ids:
            update_note("该批次还没有提交运行。")
            sync()
            return
        run_job(lambda stop: read_rows(Path(batch), ids, stop), show_result, "正在读取回图…")

    def load_runs():
        nonlocal shown_ids, run_labels, last_save_batch
        batch, old = batches.currentData(), runs.currentData()
        old_block = runs.blockSignals(True)
        try:
            runs.clear()
            items = list_workbench_runs(Path(batch)) if batch is not None else []
            shown_ids = [run["run_id"] for run in items]
            run_labels = {run["run_id"]: f"{run.get('model', '')}  ·  {run['run_id'][:8]}" for run in items}
            if shown_ids:
                runs.addItem("全部运行", None)
                for run_id in shown_ids:
                    runs.addItem(run_labels[run_id], run_id)
                runs.setCurrentIndex(max(0, runs.findData(old)))
        finally:
            runs.blockSignals(old_block)
        if last_save_batch != batch:
            last_save_batch = batch
            if set_save_batch := getattr(page, "set_save_batch", None):
                set_save_batch(batch)
        load_images()

    def load_batches():
        old = batches.currentData()
        batches.blockSignals(True)
        batches.clear()
        for path, candidate in list_workbench_batches(window.workspace):
            batches.addItem(f"{path.name}  ·  {len(candidate['selected'])} 张", str(path))
        if (index := batches.findData(old)) >= 0:
            batches.setCurrentIndex(index)
        batches.blockSignals(False)
        load_runs()

    def remember(item, column):
        if column == 0 and item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
            picks[(batches.currentData(), *item.data(0, role))] = item.checkState(0) == Qt.CheckState.Checked
            update_note()
            sync()

    def mark_visible(checked):
        tree.blockSignals(True)
        for index in range(tree.topLevelItemCount()):
            item = tree.topLevelItem(index)
            if item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                item.setCheckState(0, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
                picks[(batches.currentData(), *item.data(0, role))] = checked
        tree.blockSignals(False)
        update_note()
        sync()

    def detect():
        batch, run_ids = Path(batches.currentData()), selected_runs()

        def work(stop):
            result = detect_batch(batch, stop_event=stop)
            return result, read_rows(batch, run_ids, stop)

        def done(value):
            result, rows = value
            show_result(rows, detection_note(result))

        run_job(work, done, "正在检测本批次的回图…")

    def process(is_comparison):
        batch, run_ids = Path(batches.currentData()), selected_runs()
        selected_by_run = defaultdict(list)
        for run, image_id in selected():
            selected_by_run[run].append(image_id)
        dark_mode = dark.isChecked()

        def work(stop):
            results, errors = [], []
            for run, ids in selected_by_run.items():
                if stop.is_set():
                    break
                try:
                    if is_comparison:
                        results.extend(compare_run(batch, run, ids, stop_event=stop, dark=dark_mode))
                    else:
                        results.extend(restore_run(batch, run, ids, stop_event=stop))
                except (OSError, ValueError) as exc:
                    errors.append(f"{run[:8]}：{exc}")
            return results, errors, read_rows(batch, run_ids, stop)

        def done(value):
            results, errors, rows = value
            path_key = "comparison_path" if is_comparison else "restored_path"
            paths = [row[path_key] for row in results if row.get(path_key)]
            generated = len(paths)
            failed = len(results) - generated
            message = (f"已生成 {generated} 份对照" if is_comparison else f"已有 {generated} 张恢复稿可另保存")
            if failed:
                message += f" · {failed} 张未生成"
            if errors:
                message += f" · {len(errors)} 次运行失败（{errors[0]}）"
            show_result(rows, message)
            if is_comparison and paths:
                locations = {Path(p).parent.parent for p in paths}
                location = next(iter(locations)) if len(locations) == 1 else batch / "runs"
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(location)))
            if not is_comparison and generated and (refresh_save := getattr(page, "refresh_save", None)):
                refresh_save()

        run_job(work, done, "正在生成并排对照…" if is_comparison else "正在恢复所选图片…")

    def fill_reports():
        reports.clear()
        for title, path in report_paths():
            action = reports.addAction(title)
            action.triggered.connect(lambda _checked=False, p=path: QDesktopServices.openUrl(QUrl.fromLocalFile(str(p))))

    batches.currentIndexChanged.connect(load_runs)
    runs.currentIndexChanged.connect(load_images)
    refresh.clicked.connect(load_batches)
    scan.clicked.connect(detect)
    tree.itemChanged.connect(remember)
    pick_all.clicked.connect(lambda: mark_visible(True))
    clear.clicked.connect(lambda: mark_visible(False))
    restore.clicked.connect(lambda: process(False))
    compare.clicked.connect(lambda: process(True))
    reports.aboutToShow.connect(fill_reports)
    page.on_enter = lambda: load_batches() if not busy else None
    sync()


def detection_note(result):
    """为批次检测显示概览；逐图原因保留在技术报告。"""
    rows = result["rows"]
    warnings = sum(row["detection_status"] == "anomaly" for row in rows)
    missing = sum(row["detection_status"] == "missing" for row in rows)
    reused = result["reused"]
    message = f"已检测 {len(rows) - missing} 张 · 技术告警 {warnings} 张"
    if reused:
        message += f" · 复用 {reused} 张"
    if missing:
        message += f" · 回图不可用 {missing} 张"
    if errors := result.get("errors"):
        message += f" · 运行记录异常 {len(errors)} 项"
    return message
