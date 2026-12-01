"""桌面工作台：查看登记的文件并确认清理范围。"""

from collections import defaultdict
from pathlib import Path

from PySide6.QtCore import QPointF, Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QPainter, QPen
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from batch_image.workbench_resources import cleanup_resources, list_resources


KINDS = {"raw": "模型原始返回", "restore": "恢复稿", "compare": "并排对照", "exports": "已导出"}
STATUSES = {
    "present": "可用", "missing": "已缺失", "replaced": "文件已被替换或修改",
    "unavailable": "文件或路径无法核对", "busy": "正在使用", "protected_source": "原图库受保护",
    "candidate_unavailable": "候选记录无法核对", "registration_changed": "登记已变更",
    "unregistered": "未登记", "registry_unavailable": "资源登记无法读取",
    "receipt_unavailable": "导出登记无法读取",
}
_USER = Qt.ItemDataRole.UserRole


def _size(n):
    return f"{n:,} 字节" if n < 1024 else (
        f"{n / 1024:,.1f} KiB" if n < 1024 ** 2 else f"{n / (1024 ** 2):,.1f} MiB"
    )


def _summary(rows):
    count = sum(row["status"] == "present" for row in rows)
    return f"{count} 个文件", _size(sum(row["current_size"] for row in rows))


class _ResourceTree(QTreeWidget):
    def __init__(self):
        super().__init__()
        self.setIndentation(30)
        self.setStyleSheet("QTreeWidget::item { min-height: 26px; }")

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


class ResourcePanel(QWidget):
    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.window = window
        self.rows = {}
        self.visible_rows = []
        self.busy = False
        self.pending_refresh = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        filters = QHBoxLayout()
        self.batch_filter = QComboBox()
        self.batch_filter.addItem("全部批次")
        self.kind_filter = QComboBox()
        self.kind_filter.addItem("全部类型")
        for kind, title in KINDS.items():
            self.kind_filter.addItem(title, kind)
        self.refresh = QPushButton("刷新资源")
        self.refresh.clicked.connect(self.reload)
        self.batch_filter.currentIndexChanged.connect(self._render)
        self.kind_filter.currentIndexChanged.connect(self._render)
        filters.addWidget(self.batch_filter, 1)
        filters.addWidget(self.kind_filter, 1)
        filters.addWidget(self.refresh)
        layout.addLayout(filters)

        self.tree = _ResourceTree()
        self.tree.setHeaderLabels(["批次 / 运行 / 产物", "状态 / 数量", "占用", "路径"])
        self.tree.setColumnWidth(0, 210)
        self.tree.setColumnWidth(1, 118)
        self.tree.setColumnWidth(2, 100)
        self.tree.itemChanged.connect(self._buttons)
        self.tree.currentItemChanged.connect(self._buttons)
        layout.addWidget(self.tree, 1)

        actions = QHBoxLayout()
        self.open_location = QPushButton("打开所在目录")
        self.delete_selection = QPushButton("删除已勾选")
        self.cleanup = QPushButton("清理当前范围…")
        self.open_location.clicked.connect(self._open_location)
        self.delete_selection.clicked.connect(lambda: self._confirm(self._checked_rows()))
        self.cleanup.clicked.connect(lambda: self._confirm(self.visible_rows))
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        actions.addWidget(self.status, 1)
        for button in (self.open_location, self.delete_selection, self.cleanup):
            actions.addWidget(button)
        layout.addLayout(actions)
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
        self.window.run_job(lambda stop: list_resources(self.window.workspace), self._loaded, self._failed)

    def _set_busy(self, active):
        self.busy = active
        self.refresh.setEnabled(not active)
        self._buttons()

    def _failed(self, message):
        self._set_busy(False)
        self.status.setText(message)

    def _loaded(self, data, result=None):
        self.rows = {row["id"]: row for row in data["items"]}
        previous = self.batch_filter.currentData()
        self.batch_filter.blockSignals(True)
        self.batch_filter.clear()
        self.batch_filter.addItem("全部批次", None)
        for batch in sorted({row["batch"] for row in self.rows.values()}):
            self.batch_filter.addItem(Path(batch).name, batch)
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
        for (batch, run, kind, suffix), rows in groups.items():
            if batch not in batches:
                summary = _summary([row for row in self.visible_rows if row["batch"] == batch])
                batches[batch] = QTreeWidgetItem(self.tree, [Path(batch).name, *summary, batch])
            if (batch, run) not in runs:
                run_rows = [row for row in self.visible_rows if row["batch"] == batch and row["source"]["run_id"] == run]
                runs[batch, run] = QTreeWidgetItem(batches[batch], [f"运行 {run[:8]}", *_summary(run_rows)])
            group = QTreeWidgetItem(runs[batch, run], [KINDS[kind], *_summary(rows), suffix[0] if suffix else ""])
            group.setData(0, _USER + 1, [row["id"] for row in rows])
            if any(row["status"] == "present" for row in rows):
                group.setFlags(group.flags() | Qt.ItemFlag.ItemIsAutoTristate | Qt.ItemFlag.ItemIsUserCheckable)
                group.setCheckState(0, Qt.CheckState.Unchecked)
            for row in rows:
                path = row.get("path") or ""
                item = QTreeWidgetItem(group, [
                    Path(path).name if path else "无法定位", STATUSES.get(row["status"], "未知"),
                    _size(row["current_size"]), path,
                ])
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
        self.delete_selection.setEnabled(not self.busy and bool(self._checked_rows()))
        item = self.tree.currentItem()
        self.open_location.setEnabled(bool(item and item.text(3)))

    def _open_location(self):
        item = self.tree.currentItem()
        if item is None or not item.text(3):
            return
        path = Path(item.text(3))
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
            return list_resources(self.window.workspace), result

        self.window.run_job(worker, self._deleted, self._failed)

    def _deleted(self, result):
        self._loaded(*result)


def build_resources(window, page) -> ResourcePanel:
    panel = ResourcePanel(window, page)
    page.content.addWidget(panel)
    page.resource_panel = panel
    return panel
