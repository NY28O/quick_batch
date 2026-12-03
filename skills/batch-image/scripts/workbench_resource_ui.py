"""桌面工作台：查看登记的文件并确认清理范围。"""

from collections import defaultdict
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QHeaderView, QLabel, QPlainTextEdit,
    QPushButton, QSizePolicy, QSplitter, QStyle, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from batch_image.workbench import list_batch_choices, list_workbench_runs
from batch_image.workbench_resources import cleanup_resources, list_resources


KINDS = {"raw": "模型原始返回", "restore": "恢复稿", "compare": "并排对照", "exports": "已导出"}
COLORS = dict(zip(KINDS, ("#7778ec", "#55a997", "#ddae62", "#7892b8")))
STATUSES = {
    "present": "可用", "missing": "已缺失", "replaced": "文件已被替换或修改",
    "unavailable": "文件或路径无法核对", "busy": "正在使用", "protected_source": "原图库受保护",
    "candidate_unavailable": "候选记录无法核对", "registration_changed": "登记已变更",
    "unregistered": "未登记", "registry_unavailable": "资源登记无法读取",
    "receipt_unavailable": "导出登记无法读取",
}
_USER = Qt.ItemDataRole.UserRole


def _size(n):
    for unit, step in (("GiB", 1024 ** 3), ("MiB", 1024 ** 2), ("KiB", 1024)):
        if n >= step:
            return f"{n / step:,.1f} {unit}"
    return f"{n:,} 字节"


def _summary(rows):
    count = sum(row["status"] == "present" for row in rows)
    return f"{count} 个文件", _size(sum(row["current_size"] for row in rows))


def _path_cells(path, batch, run=None):
    if not path:
        return ""
    path = Path(path)
    tail = batch / "runs" / run if run else batch
    if path.is_relative_to(tail):
        return "…\\" + "\\".join([tail.name, *path.relative_to(tail).parts])
    return str(path)


class _ResourceTree(QTreeWidget):
    def __init__(self):
        super().__init__()
        self.setIndentation(30)
        self.setStyleSheet("""
            QTreeWidget { background:#181a21; border:0; padding:0; border-radius:0; }
            QTreeWidget::item { min-height:38px; border-bottom:1px solid #292b35; }
            QTreeWidget::item:selected { background:#282940; color:#f1f1f5; }
            QHeaderView::section { background:#20222d; border-bottom:1px solid #2a2d38; }
        """)
        self.header().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.header().setStretchLastSection(True)
        self._initial_widths = False

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = self.viewport().width()
        if not self._initial_widths and width >= 300:
            self._initial_widths = True
            for index, ratio in enumerate((.41, .14, .13)):
                self.setColumnWidth(index, int(width * ratio))

    def drawBranches(self, painter, rect, index):
        if not self.model().hasChildren(index):
            return
        expanded = self.isExpanded(index)
        rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        x = rect.left() + self.indentation() / 2 if rtl else rect.right() - self.indentation() / 2
        y = rect.center().y()
        if expanded:
            points = (QPointF(x - 5, y - 3), QPointF(x, y + 2), QPointF(x + 5, y - 3))
        else:
            direction = -1 if rtl else 1
            points = (QPointF(x - 3 * direction, y - 5), QPointF(x + 2 * direction, y),
                      QPointF(x - 3 * direction, y + 5))
        pen = QPen(QColor("#e5e5f1"))
        pen.setWidth(2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.save()
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(pen)
            painter.drawPolyline(points)
        finally:
            painter.restore()


class _SpaceMeter(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedHeight(8)
        self.values = {}
        self.setAccessibleName("各类已登记产物的占用比例")

    def set_values(self, values):
        self.values = values
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect())
        track = QPainterPath()
        track.addRoundedRect(rect, 4, 4)
        painter.fillPath(track, QColor("#2a2d38"))
        painter.setClipPath(track)
        total = sum(self.values.values())
        left = 0.0
        if total:
            for kind, color in COLORS.items():
                width = rect.width() * self.values.get(kind, 0) / total
                if width:
                    painter.fillRect(QRectF(left, 0, max(0, width - 1), rect.height()), QColor(color))
                    left += width


class ResourcePanel(QWidget):
    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.window = window
        self.rows = {}
        self.visible_rows = []
        self.batch_labels = {}
        self.run_labels = {}
        self.busy = False
        self.pending_refresh = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)
        filters = QHBoxLayout()
        self.batch_filter = QComboBox()
        self.batch_filter.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.batch_filter.setMinimumContentsLength(12)
        self.batch_filter.setMaximumWidth(162)
        self.batch_filter.addItem("全部批次")
        self.kind_filter = QComboBox()
        self.kind_filter.setMaximumWidth(136)
        self.kind_filter.addItem("全部类型")
        for kind, title in KINDS.items():
            self.kind_filter.addItem(title, kind)
        self.refresh = QPushButton("刷新资源")
        self.refresh.clicked.connect(self.reload)
        self.batch_filter.currentIndexChanged.connect(self._render)
        self.kind_filter.currentIndexChanged.connect(self._render)
        filters.addWidget(self.batch_filter)
        filters.addWidget(self.kind_filter)
        filters.addWidget(self.refresh)
        filters.addStretch(1)
        self.scope_count = QLabel("当前范围：0 个可用文件")
        self.scope_count.setObjectName("subtle")
        filters.addWidget(self.scope_count)
        layout.addLayout(filters)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setObjectName("resourceSplitter")
        splitter.setHandleWidth(12)
        splitter.setChildrenCollapsible(False)
        list_panel = QFrame()
        list_panel.setObjectName("resourceList")
        list_panel.setStyleSheet("""
            QFrame#resourceList { background:#181a21; border:1px solid #2a2d38; border-radius:8px; }
            QFrame#resourceList QLabel { background:transparent; }
        """)
        list_layout = QVBoxLayout(list_panel)
        list_layout.setContentsMargins(1, 1, 1, 1)
        list_layout.setSpacing(0)
        list_heading = QHBoxLayout()
        list_heading.setContentsMargins(14, 12, 14, 12)
        title = QLabel("产物列表")
        title.setStyleSheet("font-size:16px; font-weight:650;")
        list_heading.addWidget(title, 1)
        hierarchy = QLabel("按批次、运行与产物分组")
        hierarchy.setObjectName("subtle")
        list_heading.addWidget(hierarchy)
        list_layout.addLayout(list_heading)
        self.tree = _ResourceTree()
        self.tree.setHeaderLabels(["批次 / 运行 / 产物", "状态 / 数量", "占用", "路径"])
        self.tree.setColumnWidth(0, 196)
        self.tree.setColumnWidth(1, 84)
        self.tree.setColumnWidth(2, 82)
        self.tree.itemChanged.connect(self._buttons)
        self.tree.currentItemChanged.connect(self._buttons)
        list_layout.addWidget(self.tree, 1)
        guard = QLabel("清理仅作用于已登记产物，保留原图库、候选、请求历史和未登记文件。")
        guard.setObjectName("subtle")
        guard.setWordWrap(True)
        guard.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        guard.setContentsMargins(14, 9, 12, 9)
        guard.setStyleSheet("border-top:1px solid #2a2d38;")
        list_layout.addWidget(guard)
        splitter.addWidget(list_panel)

        side = QFrame()
        side.setObjectName("resourceSpace")
        side.setMinimumWidth(195)
        side.setStyleSheet("QFrame#resourceSpace {background:#181a21; border:1px solid #2a2d38; border-radius:8px;}"
                           "QFrame#resourceSpace QLabel {background:transparent;}")
        detail = QVBoxLayout(side)
        detail.setContentsMargins(14, 12, 14, 10)
        detail.setSpacing(8)
        space_heading = QLabel("空间占用")
        space_heading.setStyleSheet("font-size:16px; font-weight:650;")
        detail.addWidget(space_heading)
        self.space_total = QLabel("0 字节")
        self.space_total.setStyleSheet("font-size:30px; font-weight:650;")
        detail.addWidget(self.space_total)
        scope = QLabel("当前筛选范围 · 已登记产物")
        scope.setObjectName("subtle")
        detail.addWidget(scope)
        self.space_meter = _SpaceMeter()
        detail.addWidget(self.space_meter)
        self.space_kinds = {}
        for kind, name in KINDS.items():
            metrics = QHBoxLayout()
            dot = QFrame()
            dot.setFixedSize(7, 7)
            dot.setStyleSheet(f"background:{COLORS[kind]}; border-radius:2px;")
            metrics.addWidget(dot)
            metrics.addWidget(QLabel(name), 1)
            amount = QLabel("0 字节")
            metrics.addWidget(amount)
            detail.addLayout(metrics)
            self.space_kinds[kind] = amount
        divider = QFrame()
        divider.setFixedHeight(1)
        divider.setStyleSheet("background:#2a2d38;")
        detail.addWidget(divider)
        item_heading = QLabel("当前产物")
        item_heading.setStyleSheet("font-size:14px; font-weight:650;")
        detail.addWidget(item_heading)
        self.item_name = QLabel("在列表选择一项")
        self.item_name.setStyleSheet("font-weight:600;")
        self.item_name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        detail.addWidget(self.item_name)
        self.item_state = QLabel("—")
        detail.addWidget(self.item_state)
        self.item_detail = QPlainTextEdit()
        self.item_detail.setReadOnly(True)
        self.item_detail.setPlaceholderText("在列表选择一项")
        self.item_detail.setFixedHeight(54)
        self.item_detail.setStyleSheet("background:#111216; border:1px solid #2a2d38; border-radius:5px;")
        detail.addWidget(self.item_detail)
        detail.addStretch(1)
        splitter.addWidget(side)
        splitter.setCollapsible(0, False)
        splitter.setCollapsible(1, False)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        splitter.setSizes([898, 288])
        layout.addWidget(splitter, 1)

        footer = QFrame()
        footer.setObjectName("resourceFooter")
        footer.setStyleSheet("""
            QFrame#resourceFooter { background:#181a21; border:1px solid #2a2d38; border-radius:8px; }
            QFrame#resourceFooter QLabel { background:transparent; }
            QPushButton[cleanup="true"]:enabled { background:#2e2229; color:#edbec4; border-color:#61454d; }
        """)
        actions = QHBoxLayout(footer)
        actions.setContentsMargins(14, 9, 14, 9)
        self.open_location = QPushButton("打开所在目录")
        self.delete_selection = QPushButton("删除已勾选")
        self.cleanup = QPushButton("清理当前范围…")
        for button in (self.delete_selection, self.cleanup):
            button.setProperty("cleanup", True)
        self.open_location.clicked.connect(self._open_location)
        self.delete_selection.clicked.connect(lambda: self._confirm(self._checked_rows()))
        self.cleanup.clicked.connect(lambda: self._confirm(self.visible_rows))
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.checked_status = QLabel("已勾选 0 项")
        self.checked_status.setStyleSheet("font-weight:650;")
        status_box = QVBoxLayout()
        status_box.setSpacing(2)
        status_box.addWidget(self.checked_status)
        status_box.addWidget(self.status)
        note = QLabel("清理前确认将删除的文件和预计释放的空间。")
        note.setObjectName("subtle")
        note.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        status_box.addWidget(note)
        actions.addLayout(status_box, 1)
        for button in (self.open_location, self.delete_selection, self.cleanup):
            actions.addWidget(button)
        layout.addWidget(footer)
        self._buttons()

    def showEvent(self, event):
        super().showEvent(event)
        self.reload()

    def reload(self):
        if self.busy:
            self.pending_refresh = True
            return
        self._set_busy(True)
        self.status.setText("正在核对资源…")
        self.window.run_job(lambda stop: self._load_data(), self._loaded, self._failed)

    def _load_data(self):
        result = list_resources(self.window.workspace)
        batch_choices = list_batch_choices(self.window.workspace)
        result["batch_labels"] = {str(path): name for path, _, name, _ in batch_choices}
        result["run_labels"] = {}
        for path, _, _, _ in batch_choices:
            runs = list_workbench_runs(path)
            for index, run in enumerate(reversed(runs), start=1):
                label = "重跑补齐" if run.get("retry_of") or (run.get("scheduler") or {}).get("source_run_id") else ""
                result["run_labels"][(str(path), run["run_id"])] = f"运行 {index:02d} · {label or '独立运行'}"
        return result

    def _set_busy(self, active):
        self.busy = active
        self.refresh.setEnabled(not active)
        self._buttons()

    def _failed(self, message):
        self._set_busy(False)
        self.status.setText(message)

    def _loaded(self, data, result=None):
        self.rows = {row["id"]: row for row in data["items"]}
        self.batch_labels = data.get("batch_labels", {})
        self.run_labels = data.get("run_labels", {})
        previous = self.batch_filter.currentData()
        self.batch_filter.blockSignals(True)
        self.batch_filter.clear()
        self.batch_filter.addItem("全部批次", None)
        for batch in sorted({row["batch"] for row in self.rows.values()}):
            self.batch_filter.addItem(self.batch_labels.get(batch, Path(batch).name), batch)
        self.batch_filter.setCurrentIndex(max(0, self.batch_filter.findData(previous)))
        self.batch_filter.blockSignals(False)
        self._set_busy(False)
        self._render()
        if result is not None:
            skipped = result["skipped"]
            self.status.setText(f"已删除 {len(result['deleted'])} 个文件，跳过 {len(skipped)} 个")
            self.status.setToolTip("\n".join(
                f"{row.get('path') or row['id']}：{STATUSES.get(row['reason'], '无法删除')}" for row in skipped
            ))
        elif data["skipped"]:
            self.status.setText(self.status.text() + f"；{len(data['skipped'])} 条登记无法读取")
            self.status.setToolTip("\n".join(row["batch"] for row in data["skipped"]))
        if self.pending_refresh:
            self.pending_refresh = False
            self.reload()

    def _render(self, *_):
        self.tree.blockSignals(True)
        self.tree.clear()
        self.visible_rows = []
        batch_filter, kind_filter = self.batch_filter.currentData(), self.kind_filter.currentData()
        groups = defaultdict(list)
        for row in self.rows.values():
            if ((batch_filter and row["batch"] != batch_filter) or (kind_filter and row["kind"] != kind_filter)):
                continue
            self.visible_rows.append(row)
            batch = row["batch"]
            suffix = (row.get("target"), row.get("export_id")) if row.get("external") else ()
            groups[(batch, row["source"]["run_id"], row["kind"], suffix)].append(row)
        batches, runs = {}, {}
        folder_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon, None, self)
        file_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon, None, self)

        def path_hint(item, raw, directory, run=None):
            if raw:
                item.setText(3, _path_cells(raw, Path(directory), run))
                item.setData(3, _USER, raw)
                item.setToolTip(3, raw)

        for (batch, run, kind, suffix), rows in groups.items():
            if batch not in batches:
                summary = _summary([row for row in self.visible_rows if row["batch"] == batch])
                batches[batch] = QTreeWidgetItem(self.tree, [self.batch_labels.get(batch, Path(batch).name), *summary])
                path_hint(batches[batch], batch, batch)
                batches[batch].setIcon(0, folder_icon)
                font = QFont(self.tree.font())
                font.setWeight(QFont.Weight.DemiBold)
                batches[batch].setFont(0, font)
                for column in range(self.tree.columnCount()):
                    batches[batch].setBackground(column, QColor("#1b1d28"))
            if (batch, run) not in runs:
                run_rows = [row for row in self.visible_rows if row["batch"] == batch and row["source"]["run_id"] == run]
                title = self.run_labels.get((batch, run), f"运行 {run[:8]}")
                runs[batch, run] = QTreeWidgetItem(batches[batch], [title, *_summary(run_rows)])
                if (batch, run) in self.run_labels:
                    path_hint(runs[batch, run], str(Path(batch) / "runs" / run), batch)
                runs[batch, run].setIcon(0, folder_icon)
            group = QTreeWidgetItem(runs[batch, run], [KINDS[kind], *_summary(rows), suffix[0] if suffix else ""])
            group.setIcon(0, folder_icon)
            samples = [Path(row["path"]) for row in rows if row.get("path")]
            default = str(Path(batch) / "runs" / run / kind)
            if suffix or any(path.is_relative_to(Path(default)) for path in samples):
                path_hint(group, suffix[0] if suffix else default, batch, run)
            group.setData(0, _USER + 1, [row["id"] for row in rows])
            if any(row["status"] == "present" for row in rows):
                group.setFlags(group.flags() | Qt.ItemFlag.ItemIsAutoTristate | Qt.ItemFlag.ItemIsUserCheckable)
                group.setCheckState(0, Qt.CheckState.Unchecked)
            for row in rows:
                path = row.get("path") or ""
                item = QTreeWidgetItem(group, [
                    Path(path).name if path else "无法定位", STATUSES.get(row["status"], "未知"),
                    _size(row["current_size"]) if row["status"] == "present" else "—",
                ])
                path_hint(item, path, batch, run)
                item.setIcon(0, file_icon)
                item.setForeground(1, QColor("#83cfab" if row["status"] == "present" else "#edc479"))
                item.setData(0, _USER, row["id"])
                if row["status"] == "present":
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    item.setCheckState(0, Qt.CheckState.Unchecked)
            batches[batch].setExpanded(True)
            runs[batch, run].setExpanded(True)
        self.tree.blockSignals(False)
        count, size = _summary(self.visible_rows)
        self.status.setText(f"{count} · {size}")
        self.status.setToolTip("")
        by_kind = defaultdict(int)
        for row in self.visible_rows:
            by_kind[row["kind"]] += row["current_size"]
        self.space_total.setText(size)
        count = sum(row["status"] == "present" for row in self.visible_rows)
        self.scope_count.setText(f"当前范围：{count} 个可用文件")
        self.space_meter.set_values(by_kind)
        for kind, amount in self.space_kinds.items():
            amount.setText(_size(by_kind[kind]))
        self._buttons()

    def _items(self, root):
        for index in range(root.childCount()):
            item = root.child(index)
            yield item
            yield from self._items(item)

    def _checked_rows(self):
        return [self.rows[item.data(0, _USER)] for item in self._items(self.tree.invisibleRootItem())
                if item.data(0, _USER) in self.rows and item.checkState(0) == Qt.CheckState.Checked
                and self.rows[item.data(0, _USER)]["status"] == "present"]

    def _buttons(self, *_):
        self.cleanup.setEnabled(not self.busy and any(row["status"] == "present" for row in self.visible_rows))
        checked = self._checked_rows()
        selection_size = _size(sum(row["current_size"] for row in checked))
        self.checked_status.setText(f"已勾选 {len(checked)} 项" + (f" · {selection_size}" if checked else ""))
        self.delete_selection.setEnabled(not self.busy and bool(checked))
        self.delete_selection.setToolTip(f"已勾选 {len(checked)} 项 · {selection_size}"
                                         if checked else "请勾选可用文件")
        item = self.tree.currentItem()
        self.open_location.setEnabled(bool(item and item.data(3, _USER)))
        if item:
            self.item_name.setText(item.text(0))
            self.item_name.setToolTip(item.text(0))
            self.item_state.setText(f"{item.text(1)}  ·  {item.text(2)}")
            self.item_detail.setPlainText(item.data(3, _USER) or "")
        else:
            self.item_name.setText("在列表选择一项")
            self.item_name.setToolTip("")
            self.item_state.setText("—")
            self.item_detail.clear()

    def _open_location(self):
        item = self.tree.currentItem()
        if item is None or not item.data(3, _USER):
            return
        path = Path(item.data(3, _USER))
        if item.data(0, _USER) in self.rows:
            path = path.parent
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.status.setText("无法打开目录")

    def _confirm(self, rows):
        present = [row for row in rows if row["status"] == "present"]
        if self.busy or not present:
            return
        missing = [row for row in rows if row["status"] != "present"]
        dialog = QDialog(self)
        dialog.setWindowTitle("确认删除登记文件")
        dialog.resize(660, 430)
        layout = QVBoxLayout(dialog)
        count, size = _summary(present)
        layout.addWidget(QLabel(f"将删除 {count}，占用 {size}；预计跳过 {len(missing)} 项。"))
        detail = QPlainTextEdit()
        detail.setReadOnly(True)
        detail.setPlainText("\n".join(
            [f"删除：{row['path']}" for row in present] +
            [f"跳过：{row.get('path')} · {STATUSES.get(row['status'], '文件不可用')}" for row in missing]
        ))
        layout.addWidget(detail, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        accept = buttons.addButton("确认删除", QDialogButtonBox.ButtonRole.AcceptRole)
        accept.setAutoDefault(False)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self._set_busy(True)
        self.status.setText("正在核对并删除所选文件…")
        selected = [row["id"] for row in present]

        def worker(stop):
            result = cleanup_resources(self.window.workspace, selected)
            return self._load_data(), result

        self.window.run_job(worker, self._deleted, self._failed)

    def _deleted(self, result):
        self._loaded(*result)


def build_resources(window, page) -> ResourcePanel:
    panel = ResourcePanel(window, page)
    page.content.addWidget(panel)
    page.resource_panel = panel
    return panel
