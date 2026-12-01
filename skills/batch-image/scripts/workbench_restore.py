"""恢复到原画布，查看逐图技术核验结果。"""

from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import QCheckBox, QComboBox, QHBoxLayout, QLabel, QPushButton, QTreeWidget, QTreeWidgetItem

from batch_image.restore_run import compare_run, list_run_images, restore_run
from batch_image.workbench import list_workbench_batches, list_workbench_runs


def build_restore(window, page):
    choices = QHBoxLayout()
    batches, runs = QComboBox(), QComboBox()
    refresh = QPushButton("刷新")
    for label, control in (("候选批次", batches), ("提交运行", runs)):
        choices.addWidget(QLabel(label))
        choices.addWidget(control, 1)
    choices.addWidget(refresh)
    page.content.addLayout(choices)
    tree = QTreeWidget()
    tree.setHeaderLabels(("回图 / 任务", "恢复状态", "恢复稿"))
    tree.setColumnWidth(0, 220)
    tree.setColumnWidth(1, 140)
    page.content.addWidget(tree, 1)
    actions = QHBoxLayout()
    pick_all = QPushButton("全选可用回图")
    clear = QPushButton("清空已选")
    restore = QPushButton("恢复到原画布")
    restore.setObjectName("primary")
    compare = QPushButton("生成并排对照")
    dark = QCheckBox("深色底")
    report = QPushButton("打开技术报告")
    for action in (pick_all, clear, restore, compare, dark, report):
        actions.addWidget(action)
    actions.addStretch(1)
    page.content.addLayout(actions)
    note = QLabel("选择一次提交运行，默认勾选所有可用的模型回图。")
    note.setTextFormat(Qt.TextFormat.PlainText)
    note.setWordWrap(True)
    page.content.addWidget(note)

    busy = False
    user_role = Qt.ItemDataRole.UserRole

    def selected():
        return [tree.topLevelItem(i).data(0, user_role) for i in range(tree.topLevelItemCount())
                if tree.topLevelItem(i).checkState(0) == Qt.CheckState.Checked]

    def report_path():
        batch, run = batches.currentData(), runs.currentData()
        return Path(batch) / "runs" / run / "restore-report.json" if batch and run else None

    def sync():
        for button in (restore, compare):
            button.setEnabled(not busy and bool(selected()))
        path = report_path()
        report.setEnabled(not busy and path is not None and path.is_file())
        pick_all.setEnabled(not busy and tree.topLevelItemCount() > 0)
        clear.setEnabled(not busy and bool(selected()))
        for control in (batches, runs, refresh, tree):
            control.setEnabled(not busy)

    def show_images(rows):
        tree.blockSignals(True)
        tree.clear()
        for row in rows:
            diagnostics = row.get("diagnostics")
            available = row["selected"]
            if diagnostics:
                label = "技术通过" if diagnostics.get("passed") else "技术异常"
            else:
                label = "可恢复" if available else "回图不可用"
            raw_label = Path(row['raw_path']).name if row.get('raw_path') else "无回图"
            item = QTreeWidgetItem(tree, [f"{row['source_name']} / {raw_label}", label,
                                          Path(row["restored_path"]).name if row.get("restored_path") else "—"])
            item.setData(0, user_role, row["id"])
            item.setToolTip(0, row.get("raw_path") or row["source_name"])
            if diagnostics:
                parts = list(diagnostics.get("issues", ()))
                iou = diagnostics.get("iou")
                if iou is not None:
                    parts.insert(0, f"主体重叠率 {iou:.2%}（IoU {iou:.4f}）")
                item.setToolTip(1, "\n".join(parts))
                item.setForeground(1, QColor("#91d5ad" if diagnostics.get("passed") else "#fda68e"))
            if available:
                item.setCheckState(0, Qt.CheckState.Checked)
        tree.blockSignals(False)
        sync()

    def run_job(worker, success, message):
        nonlocal busy
        busy = True
        sync()
        note.setText(message)

        def failed(reason):
            nonlocal busy
            busy = False
            note.setText(reason)
            sync()

        def done(value):
            nonlocal busy
            busy = False
            success(value)
            sync()

        window.run_job(worker, done, failed)

    def load_images():
        tree.clear()
        batch, run = batches.currentData(), runs.currentData()
        if batch is None or run is None:
            note.setText("该批次还没有提交运行。")
            sync()
            return

        def loaded(rows):
            show_images(rows)
            note.setText(f"该运行共记录 {len(rows)} 张回图。")

        run_job(lambda _: list_run_images(Path(batch), run), loaded, "正在读取回图…")

    def load_runs():
        batch, old = batches.currentData(), runs.currentData()
        runs.blockSignals(True)
        runs.clear()
        if batch is not None:
            for run in list_workbench_runs(Path(batch)):
                run_id = run["run_id"]
                runs.addItem(f"{run.get('model', '')}  ·  {run_id[:8]}", run_id)
        if (index := runs.findData(old)) >= 0:
            runs.setCurrentIndex(index)
        runs.blockSignals(False)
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

    def select_all():
        load_images()

    def clear_selection():
        tree.blockSignals(True)
        for index in range(tree.topLevelItemCount()):
            item = tree.topLevelItem(index)
            if item.checkState(0) == Qt.CheckState.Checked:
                item.setCheckState(0, Qt.CheckState.Unchecked)
        tree.blockSignals(False)
        sync()

    def process(is_comparison):
        batch, run, ids = Path(batches.currentData()), runs.currentData(), selected()
        dark_mode = dark.isChecked()

        def work(stop):
            if is_comparison:
                compare_run(batch, run, ids, stop_event=stop, dark=dark_mode)
            else:
                restore_run(batch, run, ids, stop_event=stop)
            return list_run_images(batch, run)

        def done(rows):
            show_images(rows)
            if is_comparison:
                path = batch / "runs" / run / "compare"
                if path.is_dir():
                    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
                note.setText("对照任务已结束，文件可在资源管理中查看。")
            else:
                passed = sum(bool((row.get('diagnostics') or {}).get('passed')) for row in rows)
                checked = sum(row.get('diagnostics') is not None for row in rows)
                note.setText(f"本轮已核验 {checked} 张 · 技术通过 {passed} 张 · 技术异常 {checked - passed} 张")

        run_job(work, done, "正在生成所选图片的对照…" if is_comparison else "正在按主体对齐并核验…")

    batches.currentIndexChanged.connect(load_runs)
    runs.currentIndexChanged.connect(load_images)
    refresh.clicked.connect(load_batches)
    tree.itemChanged.connect(lambda *_: sync())
    pick_all.clicked.connect(select_all)
    clear.clicked.connect(clear_selection)
    restore.clicked.connect(lambda: process(False))
    compare.clicked.connect(lambda: process(True))
    report.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(report_path()))))
    page.on_enter = lambda: load_batches() if not busy else None
    sync()
