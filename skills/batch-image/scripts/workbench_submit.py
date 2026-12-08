"""批量提交页面。网络操作由工作台后台线程执行。"""

import math
import os
import time
from datetime import datetime
from pathlib import Path
from queue import Empty, SimpleQueue

from PySide6.QtCore import QEventLoop, QFile, QRect, QSize, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QImageReader, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QDialog, QFormLayout, QGridLayout,
                               QFrame, QGroupBox, QHeaderView, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMessageBox,
                               QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QSplitter, QStackedWidget,
                               QStyledItemDelegate,
                               QStyle, QStyleOptionViewItem, QTableWidget, QVBoxLayout,
                               QTableWidgetItem, QWidget)

from batch_image.capabilities import (PARAMETER_FIELDS, Gateway, is_local_codex_gateway, load_codex_gateway_config,
                                      parameter_options, supports_operation)
from batch_image.manifest import MAX_CONCURRENCY
from batch_image.parameter_adapter import adapt_parameters, selection_options
from batch_image.submission import RunRetryInbox, execute_run, preview_run, queue_run_retry, resume_run, run_status
from batch_image.workbench import (list_batch_choices, list_workbench_runs, previously_submitted_ids,
                                   recycle_workbench_batch)


STATE = {"pending": "待发送", "retry_pending": "待重试", "sending": "在途", "done": "成功", "failed": "失败", "uncertain": "待核查",
         "blocked": "输入不可用", "running": "提交中", "paused": "已暂停", "cooldown": "冷却中",
         "finished": "已完成", "stopped": "已停止", "attention": "待处理", "pausing": "正在暂停"}
FIELDS = {"operation": "模式", "size": "尺寸", "quality": "质量", "n": "输出数量",
          "output_format": "输出格式", "background": "透明背景", "transparent_format": "透明格式",
          "restriction": "组合限制"}
PARAMETER_LABELS = {"size": "输出尺寸", "quality": "输出质量", "output_format": "输出格式", "n": "每图输出数"}
PANEL_FIELDS = ("resolution", "ratio", "quality", "n", "background", "output_format")
PANEL_LABELS = {"resolution": "清晰度", "ratio": "比例", "quality": "画质", "n": "每图张数",
                 "background": "背景", "output_format": "格式"}
PANEL_COMMON = {"resolution": ("1K", "2K", "4K"), "ratio": ("1:1", "16:9", "9:16"),
                "quality": ("low", "medium", "high"), "n": (1, 2, 3),
                "background": ("opaque", "transparent"), "output_format": ("png", "jpeg", "webp")}
PANEL_RAW_FIELDS = {"resolution": "size", "ratio": "size", "quality": "quality",
                    "n": "n", "output_format": "output_format"}
_INHERIT = ("inherit",)
REASONS = {"rate_limited": "网关返回 429，原因未明", "rate_limit": "网关返回 429，短暂停发",
           "rate_limit_reduced": "网关返回 429，触发降并发保护", "auth": "网关权限错误",
           "rate_limit_exhausted": "反复收到 429，请人工核查", "service_errors": "多次服务异常，请人工核查",
           "interrupted": "上次运行中断", "manual": "人工暂停",
           "no_confirmed_response": "未收到可确认的响应", "unexpected_http_status": "网关返回异常状态",
           "request_rejected": "网关拒绝请求", "previous_process_interrupted": "上次执行时中断",
           "output_count_or_format_mismatch": "回图的数量或格式不符",
           "unsupported_image_response": "无法读取回图", "output_io_error": "回图写入失败",
           "input_unavailable_or_changed": "输入不可用或已变化"}
GROUP_KINDS = {"edit": "逐张改图", "shared": "共用一张参考图", "text": "纯文生图"}
CHECK, TASK, REFERENCE, STATUS, GROUP, DETAIL, OUTPUTS = range(7)
SUBMIT_STYLE = """
QScrollArea#submitScroll { border: none; background: #111216; }
QWidget#submitContent { background: #111216; }
QWidget#submitControls, QWidget#submitTaskPanel, QWidget#submitParameter, QWidget#submitReview,
QWidget#submitFooter, QWidget#sendPreview {
    background: #181a21; border: 1px solid #2a2d38; border-radius: 10px;
}
QWidget#submitParameter, QWidget#sendPreview { border-color: #4d4d79; }
QLabel#muted { color: #a0a6b7; font-size: 12px; background: transparent; }
QLabel#submitSection, QLabel#submitSelection, QLabel#previewValue { background: transparent; }
QLabel#submitSection { color: #f1f1f5; font-size: 16px; font-weight: 700; }
QLabel#submitSelection { color: #f1f1f5; font-size: 13px; font-weight: 650; }
QLabel#gatewayPill { color: #a0a6b7; padding: 3px 7px; border-radius: 5px; background: #22252e; }
QLabel#gatewayPill[connected="true"] { color: #8edabc; background: #1c3431; border: 1px solid #274842; }
QLabel#reviewBadge { color: #ffce8d; background: #342a20; border: 1px solid #47392b; border-radius: 4px; padding: 2px 5px; }
QPushButton#parameterSummary { text-align: left; padding-left: 10px; background: #222337; border-color: #464878; }
QPushButton#parameterSummary:checked { border-color: #7778ec; }
QPushButton#submitTextButton { padding: 2px 5px; min-height: 19px; }
QTableWidget#submitTasks, QTableWidget#submitReviewRows, QTableWidget#previewGroups {
    padding: 0; border: none; border-radius: 0; alternate-background-color: #1b1d25; background: #181a21;
}
QTableWidget#submitTasks::item, QTableWidget#submitReviewRows::item,
QTableWidget#previewGroups::item { border-bottom: 1px solid #292c37; }
QTableWidget#submitTasks QHeaderView::section, QTableWidget#previewGroups QHeaderView::section {
    border: 0; border-bottom: 1px solid #2a2d38; border-right: 1px solid #2a2d38; background: #1e2029;
    color: #a0a6b7; padding: 6px 6px;
}
QTableWidget#submitTasks QHeaderView::section:hover { border-right: 2px solid #7778ec; }
QTableWidget#previewGroups QHeaderView::section { padding: 3px 6px; }
QTableWidget#submitTasks QScrollBar:vertical { margin: 11px 0; }
QTableWidget#submitTasks QScrollBar::add-line:vertical, QTableWidget#submitTasks QScrollBar::sub-line:vertical {
    height: 11px; width: 10px; background: #262936; border: 1px solid #373a45;
}
QTableWidget#submitTasks QScrollBar::add-line:vertical { subcontrol-position: bottom; subcontrol-origin: margin; }
QTableWidget#submitTasks QScrollBar::sub-line:vertical { subcontrol-position: top; subcontrol-origin: margin; }
QSplitter::handle { background: transparent; }
QSplitter::handle:horizontal { background: #272a35; margin: 0 5px; }
QSplitter::handle:vertical { background: #272a35; margin: 5px 0; }
QSplitter::handle:hover { background: #35364e; }
QLabel#previewHidden, QLabel#previewUnknown {
    background: #272137; border: 1px solid #4d4261; border-radius: 6px; color: #e3d5fe; padding: 7px 8px;
}
QLabel#previewUnknown { background: #27231f; border-color: #4e4134; color: #f3d2a8; }
QFrame#previewTotals { background: #12141a; border: 1px solid #2a2d38; border-radius: 7px; }
QLabel#previewValue { color: #e4deff; font-size: 22px; font-weight: 700; }
"""
CONFIRM_BUTTON_STYLE = """
    QPushButton:enabled { color: #ffffff; background-color: #6259d7; border: 1px solid #8c80ee;
                          border-radius: 6px; font-weight: 650; }
    QPushButton:hover:enabled { background-color: #6e65e2; }
    QPushButton:focus:enabled { border-color: #c3b8ff; }
"""


class SubmitSplitter(QSplitter):
    orientationChanged = Signal(object)

    def resizeEvent(self, event):
        orientation = Qt.Orientation.Horizontal if event.size().width() >= 780 else Qt.Orientation.Vertical
        if self.orientation() != orientation:
            self.setOrientation(orientation)
            self.setSizes([3, 2])
            self.orientationChanged.emit(orientation)
        super().resizeEvent(event)


class SendPreview(QFrame):
    dismissed = Signal()

    def hideEvent(self, event):
        self.dismissed.emit()
        super().hideEvent(event)


class TaskNameDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        cell = QStyleOptionViewItem(option)
        self.initStyleOption(cell, index)
        name = cell.text
        cell.text = ""
        cell.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, cell, painter, cell.widget)
        painter.save()
        painter.setClipRect(option.rect)
        rect = option.rect.adjusted(7, 0, -4, 0)
        task_id = index.data(Qt.ItemDataRole.UserRole)
        font = option.font
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("#f1f1f5"))
        primary = QRect(rect.x(), rect.y() + 4, rect.width(), 20)
        painter.drawText(primary, Qt.AlignmentFlag.AlignVCenter,
                         painter.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, rect.width()))
        font.setBold(False)
        font.setPixelSize(11)
        painter.setFont(font)
        painter.setPen(QColor("#a0a6b7"))
        secondary = QRect(rect.x(), rect.y() + 25, rect.width(), 15)
        painter.drawText(secondary, Qt.AlignmentFlag.AlignVCenter, str(task_id or ""))
        painter.restore()


class StatePillDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        cell = QStyleOptionViewItem(option)
        self.initStyleOption(cell, index)
        text = cell.text
        cell.text = ""
        cell.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, cell, painter, cell.widget)
        if not text:
            return
        palette = {"成功": ("#224039", "#a6dfc6"), "失败": ("#412b31", "#ffc5ce"),
                   "可重试": ("#302a4c", "#dccfff"), "待核查": ("#3e3225", "#f2c889"),
                   "需人工确认": ("#3e3225", "#f2c889")}
        background, foreground = palette.get(text, ("#272b39", "#d5d8e8"))
        width = min(option.rect.width() - 10, option.fontMetrics.horizontalAdvance(text) + 12)
        if width <= 0:
            return
        painter.save()
        painter.setRenderHint(painter.RenderHint.Antialiasing)
        bounds = QRect(option.rect.x() + 6, option.rect.center().y() - 10, width, 21)
        painter.setPen(QColor(background).lighter(130))
        painter.setBrush(QColor(background))
        painter.drawRoundedRect(bounds, 4, 4)
        painter.setPen(QColor(foreground))
        painter.drawText(bounds, Qt.AlignmentFlag.AlignCenter,
                         option.fontMetrics.elidedText(text, Qt.TextElideMode.ElideRight, width - 6))
        painter.restore()


class BatchPicker(QComboBox):
    delete_requested = Signal(int)

    def __init__(self):
        super().__init__()
        self.rows_popup = QFrame(self, Qt.WindowType.Popup)
        outer = QVBoxLayout(self.rows_popup)
        outer.setContentsMargins(3, 3, 3, 3)
        self.popup_rows = QListWidget(self.rows_popup)
        self.popup_rows.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.popup_rows.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        outer.addWidget(self.popup_rows)
        self.popup_rows.itemActivated.connect(self._choose)
        self.popup_rows.itemClicked.connect(self._choose)
        self.popup_escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self.rows_popup)
        self.popup_escape.activated.connect(self.hidePopup)

    def showPopup(self):
        if not self.count() or not self.isEnabled():
            return
        self.popup_rows.clear()
        total_height, width = 16, self.width()
        for index in range(self.count()):
            if self.itemData(index) is None:
                item = QListWidgetItem(self.popup_rows)
                item.setFlags(Qt.ItemFlag.NoItemFlags)
                item.setSizeHint(QSize(1, 5))
                total_height += 5
                continue
            item = QListWidgetItem(self.popup_rows)
            item.setData(Qt.ItemDataRole.UserRole, index)
            item.setData(Qt.ItemDataRole.AccessibleTextRole, self.itemText(index))
            row = QWidget(self.popup_rows)
            layout = QHBoxLayout(row)
            layout.setContentsMargins(7, 1, 3, 1)
            title = QLabel(self.itemText(index), row)
            title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            title.setToolTip(self.itemText(index))
            layout.addWidget(title, 1)
            delete = QPushButton("删除", row)
            delete.setAccessibleName(f"删除批次 {self.itemText(index)}")
            delete.clicked.connect(lambda _=False, target=index: self._delete(target))
            layout.addWidget(delete)
            height = max(30, row.sizeHint().height())
            item.setSizeHint(QSize(1, height))
            self.popup_rows.setItemWidget(item, row)
            if index == self.currentIndex():
                self.popup_rows.setCurrentItem(item)
            width = max(width, row.sizeHint().width() + 38)
            total_height += height
        screen = self.screen().availableGeometry()
        position = self.mapToGlobal(self.rect().bottomLeft())
        width, height = min(width, screen.width()), min(total_height, 290, screen.height())
        position.setX(max(screen.left(), min(position.x(), screen.right() - width + 1)))
        if position.y() + height > screen.bottom():
            position.setY(max(screen.top(), self.mapToGlobal(self.rect().topLeft()).y() - height))
        self.rows_popup.setGeometry(position.x(), position.y(), width, height)
        self.rows_popup.show()
        self.popup_rows.setFocus()

    def hidePopup(self):
        self.rows_popup.hide()
        super().hidePopup()

    def _choose(self, item):
        index = item.data(Qt.ItemDataRole.UserRole)
        if index is not None:
            self.hidePopup()
            self.setCurrentIndex(index)
            self.activated.emit(index)

    def _delete(self, index):
        self.hidePopup()
        self.delete_requested.emit(index)


class CheckboxCellDelegate(QStyledItemDelegate):
    def editorEvent(self, event, model, option, index):
        # Painting stays native; the table handles the whole cell as a click target.
        return False


class CheckableRowsTable(QTableWidget):
    check_columns = None

    def __init__(self, rows, columns):
        super().__init__(rows, columns)
        self.setItemDelegateForColumn(CHECK, CheckboxCellDelegate(self))
        self._check_press = None

    def _toggle_at(self, index):
        if not index.isValid() or (self.check_columns is not None and index.column() not in self.check_columns):
            return False
        marker = self.item(index.row(), CHECK)
        if marker is None or not (marker.flags() & Qt.ItemFlag.ItemIsUserCheckable):
            return False
        marker.setCheckState(Qt.CheckState.Unchecked if marker.checkState() == Qt.CheckState.Checked
                             else Qt.CheckState.Checked)
        return True

    def mousePressEvent(self, event):
        self._check_press = (self.indexAt(event.position().toPoint()) if event.button() == Qt.MouseButton.LeftButton
                             and event.modifiers() == Qt.KeyboardModifier.NoModifier else None)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        index = self.indexAt(event.position().toPoint())
        pressed, self._check_press = self._check_press, None
        eligible = event.button() == Qt.MouseButton.LeftButton and index == pressed and index.isValid()
        super().mouseReleaseEvent(event)
        if eligible:
            self._toggle_at(index)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Space and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            if event.isAutoRepeat() or self._toggle_at(self.currentIndex()):
                return
        super().keyPressEvent(event)


class SubmitTaskTable(CheckableRowsTable):
    check_columns = (CHECK, TASK, GROUP, REFERENCE, OUTPUTS)

    def __init__(self):
        super().__init__(0, 7)
        self.manual_widths = {}
        self.automatic = False
        self.horizontalHeader().sectionResized.connect(self.track_width)

    def track_width(self, col, before, size):
        if not self.automatic and before > 0 and size > 0:
            self.manual_widths[col] = size

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit_columns()

    def fit_columns(self):
        widths = {CHECK: 40, TASK: 150, GROUP: 112, REFERENCE: 170, STATUS: 74, DETAIL: 46, OUTPUTS: 46}
        widths.update(self.manual_widths)
        active = {col: width for col, width in widths.items() if not self.isColumnHidden(col)}
        extra = max(0, self.viewport().width() - sum(active.values()))
        flexible = [col for col in (TASK, REFERENCE) if col not in self.manual_widths]
        for col in flexible:
            active[col] += extra // len(flexible)
        self.automatic = True
        for col, width in active.items():
            if self.columnWidth(col) != width:
                self.setColumnWidth(col, width)
        self.automatic = False


class ParameterPanel(QWidget):
    """参数按钮只更新用户选择，由适配器解释实际接口值。"""

    def __init__(self, controller):
        super().__init__()
        self.controller = controller
        self.buttons = {}
        self.notes = {}
        self.groups = {}
        self.choices = {}
        self.expanders = {}
        self.extras = {}
        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        for index, field in enumerate(PANEL_FIELDS):
            group = QGroupBox(PANEL_LABELS[field])
            group_layout = QVBoxLayout(group)
            group_layout.setContentsMargins(5, 4, 5, 4)
            group_layout.setSpacing(4)
            choices = QWidget()
            choices_layout = QHBoxLayout(choices)
            choices_layout.setContentsMargins(0, 0, 0, 0)
            choices_layout.setSpacing(4)
            extras = QWidget()
            extras_layout = QGridLayout(extras)
            extras_layout.setContentsMargins(0, 0, 0, 0)
            self.groups[field] = QButtonGroup(group)
            self.choices[field] = choices_layout
            self.extras[field] = extras_layout
            expander = QPushButton("更多")
            expander.setCheckable(True)
            expander.setAccessibleName("更多比例" if field == "ratio" else f"更多{PANEL_LABELS[field]}")
            expander.toggled.connect(extras.setVisible)
            expander.toggled.connect(lambda checked, b=expander: b.setText("收起" if checked else "更多"))
            self.expanders[field] = expander
            note = QLabel("")
            note.setObjectName("subtle")
            note.setWordWrap(True)
            note.setTextFormat(Qt.TextFormat.PlainText)
            self.notes[field] = note
            group_layout.addWidget(choices)
            group_layout.addWidget(extras)
            extras.hide()
            group_layout.addWidget(note)
            layout.addWidget(group, index // 2, index % 2)
        layout.setColumnStretch(0, 1)
        layout.setColumnStretch(1, 1)

    def _button(self, field, value, label):
        key = (field, value)
        if key not in self.buttons:
            button = QPushButton(label)
            button.setCheckable(True)
            button.setStyleSheet("QPushButton { padding: 4px; }"
                                 "QPushButton:checked { background: #2c2d47; border-color: #8386e8; }"
                                 "QPushButton:disabled { color: #80818c; }")
            button.clicked.connect(lambda checked, f=field, v=value:
                                   self.controller.select_panel_value(f, v) if checked else None)
            self.groups[field].addButton(button)
            self.buttons[key] = button
        return self.buttons[key]

    @staticmethod
    def _paired_geometry(field, value, selection, model, gateway_row):
        if field not in ("resolution", "ratio") or value is None:
            return None
        other = "ratio" if field == "resolution" else "resolution"
        if selection.get(other) not in (None, "default"):
            return None
        candidate = {**selection, field: value}
        for row in selection_options(model, candidate, gateway_row)[other]:
            if row["state"] == "supported" and row["value"] is not None:
                trial = adapt_parameters(model, {**candidate, other: row["value"]}, gateway_row)
                if not any(check["state"] == "conflict" for check in trial["checks"]):
                    return other, row["value"], trial["display"]["pixels"]
        return None

    def refresh(self, model, selection, raw_values, gateway_row):
        has_model = gateway_row is not None
        chosen = {key: value for key, value in raw_values.items() if value not in (None, _INHERIT)}
        chosen.update(selection)
        options = selection_options(model, chosen, gateway_row)
        pixels = adapt_parameters(model, chosen, gateway_row)["display"]["pixels"]
        self.pairs = {}
        for field in PANEL_FIELDS:
            current = selection.get(field, "default")
            if field not in selection and raw_values.get(PANEL_RAW_FIELDS.get(field)) is not None:
                current = raw_values[PANEL_RAW_FIELDS[field]]
            for (button_field, _), button in self.buttons.items():
                if button_field == field:
                    button.hide()
            disabled_reasons = []
            unverified = []
            extra_count = 0
            existing = set()
            for option in options[field]:
                value = option["value"] if option["value"] is not None else "default"
                label = {"opaque": "明确不透明", "transparent": "明确透明"}.get(value, option["label"])
                button = self._button(field, value, label)
                existing.add(value)
                state, reason = option["state"], option.get("reason")
                option_pixels = option.get("pixels")
                if has_model and state == "conflict":
                    if pair := self._paired_geometry(field, option["value"], selection, model, gateway_row):
                        self.pairs[field, value] = pair[:2]
                        state, reason, option_pixels = ("supported", f"同时选用 {pair[1]}", pair[2])
                    else:
                        disabled_reasons.append(f"{label} · {reason}")
                elif has_model and state == "unknown" and reason:
                    unverified.append(reason)
                button.setEnabled(has_model and state != "conflict")
                button.setToolTip(" · ".join(part for part in (option_pixels, reason) if part))
                common = value in ("default", *PANEL_COMMON[field])
                if common:
                    self.choices[field].addWidget(button)
                else:
                    self.extras[field].addWidget(button, extra_count // 4, extra_count % 4)
                    extra_count += 1
                button.show()
            expander = self.expanders[field]
            self.choices[field].addWidget(expander)
            expander.setVisible(extra_count > 0)
            expander.setEnabled(has_model and extra_count > 0)
            current_button = self.buttons.get((field, current)) if current in existing else None
            if current_button is not None:
                current_button.setChecked(True)
            else:
                group = self.groups[field]
                group.setExclusive(False)
                if group.checkedButton() is not None:
                    group.checkedButton().setChecked(False)
                group.setExclusive(True)
            notes = []
            if field == "resolution" and pixels:
                notes.append(f"请求尺寸：{pixels}")
            if current_button is not None and current not in ("default", *PANEL_COMMON[field]):
                notes.append(f"当前：{current_button.text()}")
            if disabled_reasons:
                # 详细原因也保留在各按钮上，折叠区不撑高任务列表。
                notes.extend(dict.fromkeys(disabled_reasons[:2]))
            if unverified:
                notes.extend(dict.fromkeys(unverified))
            self.notes[field].setText("；".join(notes))
            self.notes[field].setVisible(bool(notes))


def move_batch_to_trash(path):
    return QFile(str(path)).moveToTrash()


class SubmitController:
    def __init__(self, window, page):
        self.window, self.page = window, page
        self.catalog = self.gateway = self.stop = None
        self.busy = False
        self.events = SimpleQueue()
        self.rows = {}
        self.unchecked = {}
        self.checked_history = {}
        self.shown_batch = None
        self.gateway_batch = None
        self.past_ids = set()
        self.history = []
        self.task_data = {}
        self.task_states = {}
        self.task_details = {}
        self.review_source = None
        self.review_items = {}
        self.retry_inbox = RunRetryInbox()
        self.active_run_id = None
        self.deferred_retries = {}
        self.automating = False
        self.confirming = False
        self.loading = False
        self.load_ready = True
        self.load_generation = 0
        self.load_stop = None
        self.thumbnail_job = None
        self.thumbnail_generation = 0
        self.thumbnail_updates = SimpleQueue()
        self.status = QLabel("刷新模型列表后选择本次运行配置。")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.batch = BatchPicker()
        self.batch.delete_requested.connect(lambda index: self.recycle_batches([index]))
        self.manage_batch = QPushButton("批次管理")
        self.manage_batch.clicked.connect(self.open_batch_manager)
        self.batch_manager = None
        self.environment_endpoint = os.environ.get("BATCH_IMAGE_BASE_URL", "").strip()
        self.allow_environment_key = True
        self.endpoint = QLineEdit(self.environment_endpoint)
        self.endpoint.setPlaceholderText("留空时，「刷新模型」自动连接本机 Codex++")
        self.endpoint.textEdited.connect(self.approve_typed_endpoint)
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("留空使用 BATCH_IMAGE_API_KEY")
        self.model = QComboBox()
        self.background = QCheckBox("请求透明背景")
        self.parameters = {key: QComboBox() for key in PARAMETER_FIELDS}
        self.capability_note = QLabel("请先刷新并选择模型。")
        self.capability_note.setTextFormat(Qt.TextFormat.PlainText)
        self.capability_note.setWordWrap(True)
        self._background_unavailable = False
        self._supports_edit = True
        self._values = {key: None for key in PARAMETER_FIELDS}
        self._legacy_fields = set()
        self._parameter_selection = {}
        self.parameter_panel = ParameterPanel(self)
        self.model_list_state = QLabel("模型列表未更新")
        self.gateway_state = QLabel("○ 网关未连接")
        self.gateway_state.setObjectName("gatewayPill")
        self.gateway_state.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.local_check_state = QLabel("本地参数检查：未检查")
        for label in (self.model_list_state, self.local_check_state):
            label.setTextFormat(Qt.TextFormat.PlainText)
        self.limit = QSpinBox()
        self.limit.setRange(1, MAX_CONCURRENCY)
        self.limit.setValue(MAX_CONCURRENCY)
        self.run = QComboBox()
        self.reload = QPushButton("刷新")
        self.fetch = QPushButton("刷新模型")
        self.check = QPushButton("检查当前设置")
        self.send = QPushButton("预览发送")
        self.send.setObjectName("primary")
        self.pause = QPushButton("暂停")
        self.resume = QPushButton("继续此运行")
        self.review_uncertain = QPushButton("检测本地回图")
        self.retry_uncertain = QPushButton("手动重跑")
        self.auto_retry = QPushButton("启动自动重跑")
        self.stop_auto = QPushButton("停止自动重跑")
        self.max_rounds = QSpinBox()
        self.max_rounds.setRange(1, 99)
        self.max_rounds.setValue(3)
        self.max_rounds.setPrefix("最多 ")
        self.max_rounds.setSuffix(" 轮")
        self.auto_requeue = QCheckBox("可重试失败自动回队")
        self.requeue_selected = QPushButton("加入当前队列")
        self.auto_requeue.toggled.connect(self.refresh_retry_policy)
        self.max_rounds.valueChanged.connect(self.refresh_retry_policy)
        self.requeue_selected.clicked.connect(self.queue_selected_retries)
        self.auto_retry.setToolTip("每轮先检查本地回图，仅重试明确可重试的失败，并等待网关冷却。")
        self.timing = QPushButton("用时记录")
        self.all = QPushButton("全选筛选结果")
        self.none = QPushButton("取消筛选结果勾选")
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索任务名称、编号或参考图")
        self.search.setClearButtonEnabled(True)
        self.group_filter = QComboBox()
        self.status_filter = QComboBox()
        self.group_filter.setMinimumWidth(144)
        self.status_filter.setMinimumWidth(110)
        self.status_filter.addItem("全部状态", None)
        for state in ("pending", "retry_pending", "sending", "done", "failed", "uncertain", "blocked", "historical"):
            self.status_filter.addItem(STATE.get(state, "已有运行"), state)
        self.selection_note = QLabel()
        self.selection_note.setWordWrap(True)
        self.batch_totals = QLabel()
        self.reference_progress = QLabel()
        self.reference_progress.setObjectName("muted")
        self.reference_progress.setWordWrap(True)
        self.reference_progress.hide()
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setVisible(False)
        self.details.setMaximumHeight(130)
        self.tasks = SubmitTaskTable()
        self.tasks.setObjectName("submitTasks")
        self.tasks.setMinimumHeight(150)
        self.tasks.setHorizontalHeaderLabels(["☐", "任务名称", "输入图片", "状态", "任务组", "详情", "出图"])
        self.tasks.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.tasks.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tasks.setWordWrap(False)
        self.tasks.setShowGrid(False)
        self.tasks.setAlternatingRowColors(True)
        self.tasks.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tasks.setCornerButtonEnabled(False)
        self.tasks.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.tasks.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.tasks.verticalScrollBar().setSingleStep(24)
        self.tasks.setIconSize(QSize(38, 31))
        self.tasks.verticalHeader().setDefaultSectionSize(46)
        self.tasks.verticalHeader().hide()
        header = self.tasks.horizontalHeader()
        header.setMinimumSectionSize(32)
        for col in range(self.tasks.columnCount()):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        header.moveSection(header.visualIndex(GROUP), 2)
        header.setSectionsClickable(True)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.sectionClicked.connect(self.task_header_clicked)
        self.tasks.setItemDelegateForColumn(TASK, TaskNameDelegate(self.tasks))
        self.tasks.setItemDelegateForColumn(STATUS, StatePillDelegate(self.tasks))
        self.tasks.setColumnHidden(DETAIL, True)
        self.tasks.fit_columns()
        self.tasks.itemChanged.connect(self.remember_selection)
        self.tasks.cellClicked.connect(self.show_task_detail)
        self.tasks.cellDoubleClicked.connect(lambda row, col: self.show_task_detail(row, DETAIL)
                                             if col == TASK else None)
        self.expanded_task = None
        self.inline_detail = None
        self.review_table = CheckableRowsTable(0, 3)
        self.review_table.setObjectName("submitReviewRows")
        self.review_table.setHorizontalHeaderLabels(["选择", "任务名称", "核查结果"])
        self.review_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.review_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.review_table.setWordWrap(False)
        self.review_table.setShowGrid(False)
        self.review_table.verticalHeader().hide()
        self.review_table.horizontalHeader().hide()
        self.review_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.review_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self.review_table.horizontalHeader().setStretchLastSection(True)
        self.review_table.setColumnWidth(1, 115)
        self.review_table.setMinimumHeight(95)
        self.review_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.review_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.review_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.review_table.setItemDelegateForColumn(1, TaskNameDelegate(self.review_table))
        self.review_table.setItemDelegateForColumn(2, StatePillDelegate(self.review_table))
        self.review_table.itemChanged.connect(self.update_buttons)

        self.controls = controls = QFrame()
        controls.setObjectName("submitControls")
        form = QGridLayout(controls)
        form.setContentsMargins(13, 10, 13, 11)
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(4)
        self.connection = QPushButton("连接设置")
        self.parameter_button = QPushButton("网关默认")
        self.parameter_button.setObjectName("parameterSummary")
        self.parameter_button.setAccessibleName("参数摘要")
        self.parameter_button.setCheckable(True)
        self.batch.setMinimumContentsLength(9)
        self.batch.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.batch.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.batch.setMinimumWidth(55)
        batch_controls = QWidget()
        batch_layout = QHBoxLayout(batch_controls)
        batch_layout.setContentsMargins(0, 0, 0, 0)
        batch_layout.setSpacing(6)
        batch_layout.addWidget(self.batch, 1)
        batch_layout.addWidget(self.manage_batch)
        self.model.setMinimumContentsLength(7)
        self.model.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.model.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.model.setMinimumWidth(98)
        self.parameter_button.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.parameter_button.setMinimumWidth(76)
        for text, col, span in (("批次", 0, 1), ("模型", 1, 2), ("网关地址与密钥", 3, 1), ("参数", 4, 1)):
            label = QLabel(text)
            label.setObjectName("muted")
            form.addWidget(label, 0, col, 1, span)
        for col, widget in enumerate((batch_controls, self.model, self.fetch, self.connection, self.parameter_button)):
            form.addWidget(widget, 1, col)
        for col, stretch in ((0, 4), (1, 3), (4, 3)):
            form.setColumnStretch(col, stretch)
        self.connection_popup = QDialog(page, Qt.WindowType.Popup)
        self.connection_popup.setWindowTitle("连接设置")
        popup_form = QFormLayout(self.connection_popup)
        popup_form.addRow("网关地址", self.endpoint)
        popup_form.addRow("密钥", self.key)
        popup_form.addRow(self.model_list_state)
        apply_connection = QPushButton("应用并刷新模型")
        popup_form.addRow(apply_connection)
        apply_connection.clicked.connect(self.connection_popup.hide)
        apply_connection.clicked.connect(self.discover)
        self.parameter_popup = QFrame()
        self.parameter_popup.setObjectName("submitParameter")
        popup_layout = QVBoxLayout(self.parameter_popup)
        popup_layout.setContentsMargins(12, 9, 12, 10)
        popup_layout.setSpacing(6)
        parameter_head = QHBoxLayout()
        parameter_head.addWidget(self.section_label("参数设置"))
        parameter_head.addStretch(1)
        close_params = QPushButton("×")
        close_params.setObjectName("submitTextButton")
        close_params.setAccessibleName("关闭参数设置")
        parameter_head.addWidget(close_params)
        popup_layout.addLayout(parameter_head)
        compact_widget = QWidget()
        compact = QGridLayout(compact_widget)
        compact.setContentsMargins(0, 0, 0, 0)
        compact.setVerticalSpacing(3)
        compact.setHorizontalSpacing(6)
        self.quick_parameters = {}
        for index, (field, title) in enumerate((("size", "尺寸"), ("quality", "质量"), ("output_format", "格式"),
                                                ("n", "每项回图数"), ("background", "背景"), ("limit", "并发上限"))):
            row, col = divmod(index, 3)
            label = QLabel(title)
            label.setObjectName("muted")
            combo = self.limit if field == "limit" else QComboBox()
            if field != "limit":
                self.quick_parameters[field] = combo
                combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
                combo.setMinimumContentsLength(3)
                combo.activated.connect(lambda _, key=field: self.select_quick_parameter(key))
            combo.setAccessibleName(title)
            compact.addWidget(label, row * 2, col)
            compact.addWidget(combo, row * 2 + 1, col)
            compact.setColumnStretch(col, 1)
        popup_layout.addWidget(compact_widget)
        self.advanced_parameters = QPushButton("更多参数 ▾")
        self.advanced_parameters.setObjectName("submitTextButton")
        self.advanced_parameters.setCheckable(True)
        popup_layout.addWidget(self.advanced_parameters, alignment=Qt.AlignmentFlag.AlignLeft)
        parameters = QWidget(self.parameter_popup)
        popup_layout.addWidget(parameters)
        parameters.hide()
        def show_advanced(visible):
            parameters.setVisible(visible)
            compact_widget.setHidden(visible)
            self.advanced_parameters.setText("返回参数摘要" if visible else "更多参数")
            popup_layout.invalidate()
            self.parameter_popup.setMinimumHeight(popup_layout.minimumSize().height())
        self.advanced_parameters.toggled.connect(show_advanced)
        parameters.setObjectName("parameterSettings")
        params_layout = QGridLayout(parameters)
        params_layout.setContentsMargins(0, 0, 0, 0)
        params_layout.addWidget(self.parameter_panel, 1, 0, 1, 4)
        more_parameters = QPushButton("更多接口选项 · 沿用冻结参数")
        more_parameters.setCheckable(True)
        params_layout.addWidget(more_parameters, 2, 0, 1, 4)
        advanced = QWidget()
        advanced_layout = QGridLayout(advanced)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        for index, (key, combo) in enumerate(self.parameters.items()):
            row, offset = index // 2, (index % 2) * 2
            label = QLabel(PARAMETER_LABELS[key])
            label.setBuddy(combo)
            combo.setAccessibleName(PARAMETER_LABELS[key])
            advanced_layout.addWidget(label, row, offset)
            advanced_layout.addWidget(combo, row, offset + 1)
        advanced_layout.setColumnStretch(1, 1)
        advanced_layout.setColumnStretch(3, 1)
        params_layout.setColumnStretch(1, 1)
        params_layout.setColumnStretch(3, 1)
        params_layout.addWidget(advanced, 3, 0, 1, 4)
        advanced.hide()
        more_parameters.toggled.connect(advanced.setVisible)
        params_layout.addWidget(self.capability_note, 4, 0, 1, 4)
        self.parameter_popup.hide()
        close_params.clicked.connect(lambda: self.parameter_button.setChecked(False))
        self.connection.clicked.connect(lambda: self.show_popup(self.connection_popup, self.connection))
        self.parameter_button.toggled.connect(self.toggle_parameters)

        task_panel = QFrame()
        task_panel.setObjectName("submitTaskPanel")
        task_layout = QVBoxLayout(task_panel)
        task_layout.setContentsMargins(0, 0, 0, 0)
        task_layout.setSpacing(0)
        task_top = QHBoxLayout()
        task_top.setContentsMargins(13, 11, 13, 9)
        task_top.addWidget(self.section_label("任务列表"))
        self.batch_totals.setObjectName("muted")
        task_top.addWidget(self.batch_totals, 1)
        self.history_button = QPushButton("历史运行")
        self.history_popup = QDialog(page, Qt.WindowType.Popup)
        self.history_popup.setWindowTitle("历史运行")
        history_layout = QVBoxLayout(self.history_popup)
        history_layout.addWidget(self.run)
        for button in (self.resume, self.pause, self.timing):
            history_layout.addWidget(button)
        self.history_button.clicked.connect(lambda: self.show_popup(self.history_popup, self.history_button))
        task_top.addWidget(self.history_button)
        task_layout.addLayout(task_top)
        filters = QHBoxLayout()
        filters.setContentsMargins(13, 0, 13, 11)
        filters.addWidget(self.search, 1)
        filters.addWidget(self.group_filter)
        filters.addWidget(self.status_filter)
        task_layout.addLayout(filters)
        self.preview_filter_summary = QWidget()
        preview_filter_layout = QHBoxLayout(self.preview_filter_summary)
        preview_filter_layout.setContentsMargins(13, 0, 13, 7)
        self.preview_filter_note = QLabel()
        self.preview_filter_note.setObjectName("muted")
        self.preview_filter_note.setWordWrap(True)
        preview_filter_layout.addWidget(self.preview_filter_note, 1)
        self.preview_check_note = QLabel()
        self.preview_check_note.setObjectName("muted")
        preview_filter_layout.addWidget(self.preview_check_note)
        task_layout.addWidget(self.preview_filter_summary)
        self.preview_filter_summary.hide()
        task_layout.addWidget(self.tasks, 1)
        task_layout.addWidget(self.details)
        task_foot = QHBoxLayout()
        task_foot.setContentsMargins(13, 10, 13, 10)
        self.filter_note = QLabel()
        self.filter_note.setObjectName("muted")
        self.filter_note.setWordWrap(True)
        task_foot.addWidget(self.filter_note, 1)
        self.check_note = QLabel()
        self.check_note.setObjectName("muted")
        task_foot.addWidget(self.check_note)
        self.clear_filters = QPushButton("清除筛选")
        self.clear_filters.setObjectName("submitTextButton")
        self.clear_filters.clicked.connect(self.reset_filters)
        task_foot.addWidget(self.clear_filters)
        task_layout.addLayout(task_foot)

        review_panel = QFrame()
        review_panel.setObjectName("submitReview")
        review_layout = QVBoxLayout(review_panel)
        review_layout.setContentsMargins(12, 11, 12, 11)
        review_layout.setSpacing(7)
        review_top = QHBoxLayout()
        review_top.addWidget(self.section_label("待核查"))
        self.review_badge = QLabel("0 项")
        self.review_badge.setObjectName("reviewBadge")
        review_top.addWidget(self.review_badge)
        review_top.addStretch(1)
        review_top.addWidget(self.review_uncertain)
        review_layout.addLayout(review_top)
        self.review_note = QLabel("先选择历史运行，再检测本地回图。")
        self.review_note.setObjectName("muted")
        self.review_note.setWordWrap(True)
        review_layout.addWidget(self.review_note)
        review_layout.addWidget(self.review_table, 1)
        queue_actions = QHBoxLayout()
        queue_actions.addWidget(self.auto_requeue)
        queue_actions.addStretch(1)
        queue_actions.addWidget(self.requeue_selected)
        review_layout.addLayout(queue_actions)
        auto_actions = QHBoxLayout()
        auto_actions.addWidget(self.retry_uncertain)
        auto_actions.addStretch(1)
        auto_actions.addWidget(self.max_rounds)
        auto_actions.addWidget(self.auto_retry)
        review_layout.addLayout(auto_actions)
        review_layout.addWidget(self.stop_auto)
        retry_hint = QLabel("每轮先查本地；仅重试可重试项并等待网关冷却，自动重跑可随时停止。")
        retry_hint.setWordWrap(True)
        retry_hint.setObjectName("muted")
        review_layout.addWidget(retry_hint)
        self.stop_auto.hide()
        page.content.addWidget(controls)
        self.review_side = QWidget()
        side_layout = QVBoxLayout(self.review_side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(10)
        side_layout.addWidget(self.parameter_popup, 0, Qt.AlignmentFlag.AlignTop)
        side_layout.addWidget(review_panel, 1)
        self.side = QStackedWidget()
        self.side.setMinimumWidth(301)
        self.side.addWidget(self.review_side)
        self.splitter = SubmitSplitter(Qt.Orientation.Horizontal, page)
        self.splitter.setHandleWidth(12)
        self.splitter.addWidget(task_panel)
        self.splitter.addWidget(self.side)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setSizes([842, 344])
        page.content.addWidget(self.splitter, 1)
        add_actions = getattr(page, "heading_actions", None)
        if add_actions is not None:
            add_actions.addWidget(self.gateway_state)
        footer_panel = QFrame()
        footer_panel.setObjectName("submitFooter")
        footer = QHBoxLayout(footer_panel)
        footer.setContentsMargins(13, 10, 13, 10)
        footer_text = QVBoxLayout()
        footer_text.setSpacing(2)
        self.selection_note.setObjectName("submitSelection")
        footer_text.addWidget(self.selection_note)
        self.status.setObjectName("muted")
        self.status.setMaximumHeight(46)
        footer_text.addWidget(self.status)
        footer_text.addWidget(self.reference_progress)
        footer.addLayout(footer_text, 1)
        self.send.setMinimumWidth(110)
        self.footer_pause = QPushButton("暂停")
        self.footer_resume = QPushButton("继续此运行")
        self.footer_pause.hide()
        self.footer_resume.hide()
        self.footer_pause.clicked.connect(self.pause_current)
        self.footer_resume.clicked.connect(self.resume_current)
        footer.addWidget(self.footer_pause)
        footer.addWidget(self.footer_resume)
        footer.addWidget(self.send)
        self.compact_back = QPushButton("返回检查")
        self.compact_confirm = QPushButton("确认发送")
        self.compact_confirm.setMinimumWidth(110)
        self.compact_confirm.setObjectName("submitConfirm")
        self.compact_confirm.setStyleSheet(CONFIRM_BUTTON_STYLE)
        footer.addWidget(self.compact_back)
        footer.addWidget(self.compact_confirm)
        self.compact_back.hide()
        self.compact_confirm.hide()
        page.body.addWidget(footer_panel)
        if scroll := page.findChild(QScrollArea):
            scroll.setObjectName("submitScroll")
            scroll.widget().setObjectName("submitContent")
            scroll.viewport().setStyleSheet("background: #111216;")
        page.setStyleSheet(SUBMIT_STYLE)
        self.reload.clicked.connect(self.refresh_batches)
        self.batch.currentIndexChanged.connect(self.select_batch)
        self.run.currentIndexChanged.connect(self.select_run)
        self.fetch.clicked.connect(self.discover)
        self.check.clicked.connect(lambda: self.preview(False))
        self.send.clicked.connect(lambda: self.preview(True))
        self.pause.clicked.connect(self.pause_current)
        self.resume.clicked.connect(self.resume_current)
        self.review_uncertain.clicked.connect(self.inspect_uncertain)
        self.retry_uncertain.clicked.connect(self.retry_selected_uncertain)
        self.auto_retry.clicked.connect(self.start_auto_retry)
        self.stop_auto.clicked.connect(self.pause_current)
        self.timing.clicked.connect(self.show_timing)
        self.all.clicked.connect(lambda: self.mark_tasks(Qt.CheckState.Checked))
        self.none.clicked.connect(lambda: self.mark_tasks(Qt.CheckState.Unchecked))
        self.search.textChanged.connect(self.apply_filters)
        self.group_filter.currentIndexChanged.connect(self.apply_filters)
        self.status_filter.currentIndexChanged.connect(self.apply_filters)
        self.endpoint.textChanged.connect(self.gateway_address_changed)
        self.key.textChanged.connect(self.forget_catalog)
        self.model.currentIndexChanged.connect(self.refresh_parameters)
        self.model.currentIndexChanged.connect(self.update_model_tooltip)
        self.background.toggled.connect(self.change_old_background)
        self.limit.valueChanged.connect(self.invalidate_check)
        for key, combo in self.parameters.items():
            combo.currentIndexChanged.connect(lambda index, field=key: self.change_parameter(field) if index >= 0 else None)
        self.timer = QTimer(page)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self.drain_events)
        self.timer.start()
        page.on_enter = self.refresh_batches
        page.on_leave = self.leave_page
        self.refresh_parameters()

    @staticmethod
    def section_label(text):
        label = QLabel(text)
        label.setObjectName("submitSection")
        label.setTextFormat(Qt.TextFormat.PlainText)
        return label

    def toggle_parameters(self, opened):
        self.parameter_popup.setVisible(opened)
        self.parameter_popup.setMinimumHeight(self.parameter_popup.layout().minimumSize().height())
        self.parameter_button.setToolTip("关闭参数设置" if opened else "打开参数设置")

    def reset_filters(self):
        self.search.clear()
        self.group_filter.setCurrentIndex(0)
        self.status_filter.setCurrentIndex(0)

    def task_header_clicked(self, column):
        if column != CHECK or self.busy or self.confirming or self.loading:
            return
        visible = [self.tasks.item(row, CHECK).checkState() for row in self.rows.values()
                   if not self.tasks.isRowHidden(row)]
        self.mark_tasks(Qt.CheckState.Unchecked if visible and all(value == Qt.CheckState.Checked for value in visible)
                        else Qt.CheckState.Checked)

    def select_quick_parameter(self, field):
        kind, value = self.quick_parameters[field].currentData()
        if kind == "panel":
            if field == "size":
                if value == "default":
                    self.select_panel_value("ratio", "default")
                    self.select_panel_value("resolution", "default")
                else:
                    self.select_panel_value("resolution", value[0])
                    self.select_panel_value("ratio", value[1])
            else:
                self.select_panel_value(field, value)
        else:
            combo = self.parameters[field]
            combo.setCurrentIndex(combo.findData(value))

    @staticmethod
    def option_index(combo, data):
        return next((index for index in range(combo.count()) if combo.itemData(index) == data), -1)

    def refresh_quick_parameters(self):
        panel = self._parameter_selection
        model = self.model_id()
        gateway_row = (self.catalog.models[model] if self.catalog and model in self.catalog.models else {})
        gateway_row = {**gateway_row, "endpoint": self.endpoint.text()}
        for field, combo in self.quick_parameters.items():
            before = combo.blockSignals(True)
            combo.clear()
            combo.addItem("网关默认", ("panel", "default"))
            current = None
            if field == "size":
                geometry = {("1K", "1:1"): "1024 × 1024", ("2K", "16:9"): "2048 × 1152",
                            ("2K", "1:1"): "2048 × 2048", ("4K", "1:1"): "4096 × 4096"}
                resolution, ratio = panel.get("resolution"), panel.get("ratio")
                if resolution or ratio:
                    current = ("panel", (resolution or "1K", ratio or "1:1"))
                    geometry.setdefault(current[1], f"{resolution or '1K'} · {ratio or '1:1'}")
                for pair, label in geometry.items():
                    if all((button := self.parameter_panel.buttons.get((name, value))) is not None and button.isEnabled()
                           for name, value in zip(("resolution", "ratio"), pair)) or ("panel", pair) == current:
                        options = adapt_parameters(model, {"resolution": pair[0], "ratio": pair[1]}, gateway_row)
                        if pixels := options["display"]["pixels"]:
                            label = pixels.replace("×", " × ")
                        combo.addItem(label, ("panel", pair))
            else:
                choices = {"low": "低", "medium": "标准", "high": "高", "opaque": "不透明",
                           "transparent": "透明", "png": "PNG", "jpeg": "JPEG", "webp": "WebP"}
                for (name, value), button in self.parameter_panel.buttons.items():
                    if name == field and value != "default" and (button.isEnabled() or panel.get(field) == value):
                        label = f"{value} 张 / 任务" if field == "n" else choices.get(value, str(value))
                        combo.addItem(label, ("panel", value))
                if field in panel:
                    current = ("panel", panel[field])
            if field in self.parameters:
                raw = self.parameters[field]
                for index in range(raw.count()):
                    value = raw.itemData(index)
                    if value is not None and self.option_index(combo, ("panel", value)) < 0:
                        combo.addItem(raw.itemText(index), ("raw", value))
                if current is None and self._values.get(field) is not None:
                    value = self._values[field]
                    current = ("panel", value) if self.option_index(combo, ("panel", value)) >= 0 else ("raw", value)
            combo.setCurrentIndex(max(0, self.option_index(combo, current)))
            combo.blockSignals(before)

    @staticmethod
    def show_popup(popup, anchor):
        popup.adjustSize()
        screen = anchor.screen().availableGeometry()
        point = anchor.mapToGlobal(anchor.rect().bottomRight())
        x = min(max(screen.left(), point.x() - popup.width()), screen.right() - popup.width() + 1)
        y = min(point.y() + 3, screen.bottom() - popup.height() + 1)
        popup.move(x, max(screen.top(), y))
        popup.show()

    def open_batch_manager(self):
        if not self.manage_batch.isEnabled() or (self.batch_manager and self.batch_manager.isVisible()):
            return
        dialog = self.batch_manager = QDialog(self.page)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.destroyed.connect(lambda *_: setattr(self, "batch_manager", None))
        dialog.setWindowTitle("批次管理")
        dialog.resize(570, 320)
        layout = QVBoxLayout(dialog)
        search = QLineEdit()
        search.setPlaceholderText("搜索批次")
        search.setClearButtonEnabled(True)
        layout.addWidget(search)
        entries = [index for index in range(self.batch.count()) if self.batch.itemData(index) is not None]
        table = CheckableRowsTable(len(entries), 4)
        table.check_columns = (0, 1)
        table.setHorizontalHeaderLabels(["选择", "批次名称", "状态", "操作"])
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.verticalHeader().hide()
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        table.setColumnWidth(3, 124)
        layout.addWidget(table, 1)
        foot = QHBoxLayout()
        count = QLabel()
        open_folder = QPushButton("打开批次目录")
        delete_marked = QPushButton("删除选中")
        close = QPushButton("关闭")
        foot.addWidget(count, 1)
        foot.addWidget(open_folder)
        foot.addWidget(delete_marked)
        foot.addWidget(close)
        layout.addLayout(foot)

        def open_entry(index):
            dialog.close()
            self.batch.setCurrentIndex(index)

        def open_directory():
            row = table.currentRow()
            if row < 0 or table.isRowHidden(row):
                return
            path = self.batch.itemData(entries[row])[0]
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                QMessageBox.warning(dialog, "打开批次目录", "无法打开批次目录。")

        for row, index in enumerate(entries):
            marker = QTableWidgetItem()
            marker.setCheckState(Qt.CheckState.Unchecked)
            table.setItem(row, 0, marker)
            table.setItem(row, 1, QTableWidgetItem(self.batch.itemText(index)))
            path = self.batch.itemData(index)[0]
            recorded = (path / "first-send.json").is_file() or next((path / "runs").glob("*/run.json"), None) is not None
            table.setItem(row, 2, QTableWidgetItem("有运行记录" if recorded else "未正式发送"))
            actions = QWidget()
            buttons = QHBoxLayout(actions)
            buttons.setContentsMargins(2, 1, 2, 1)
            buttons.setSpacing(4)
            open_button, delete_button = QPushButton("打开"), QPushButton("删除")
            open_button.clicked.connect(lambda _=False, target=index: open_entry(target))
            delete_button.clicked.connect(lambda _=False, target=index: self.recycle_batches([target], dialog))
            buttons.addWidget(open_button)
            buttons.addWidget(delete_button)
            table.setCellWidget(row, 3, actions)
            table.setRowHeight(row, 35)

        def marked():
            return [index for row, index in enumerate(entries)
                    if table.item(row, 0).checkState() == Qt.CheckState.Checked]

        def update(*_):
            term = search.text().strip().casefold()
            for row, index in enumerate(entries):
                table.setRowHidden(row, term not in self.batch.itemText(index).casefold())
            n = len(marked())
            count.setText(f"已选 {n} 个批次")
            delete_marked.setEnabled(bool(n))
            open_folder.setEnabled(table.currentRow() >= 0 and not table.isRowHidden(table.currentRow()))

        search.textChanged.connect(update)
        table.itemChanged.connect(update)
        table.currentCellChanged.connect(update)
        open_folder.clicked.connect(open_directory)
        delete_marked.clicked.connect(lambda: self.recycle_batches(marked(), dialog))
        close.clicked.connect(dialog.close)
        update()
        dialog.open()

    def recycle_batches(self, indexes, dialog=None):
        choices = [(self.batch.itemText(index), item[0]) for index in dict.fromkeys(indexes)
                   if (item := self.batch.itemData(index))]
        if not choices or not self.manage_batch.isEnabled():
            return
        names = "\n".join(label for label, _ in choices[:10])
        if len(choices) > 10:
            names += f"\n… 共 {len(choices)} 个批次"
        answer = QMessageBox.question(
            dialog or self.page, "确认移入回收站",
            f"将所选批次移入系统回收站？\n\n{names}\n\n"
            "此批次的任务、运行记录和批次目录内的回图将一并移入回收站。"
            "原图、共用参考图和已导出到其他目录的文件会保留。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        if dialog:
            dialog.close()
        self.cancel_thumbnails()
        workspace = self.window.workspace

        def recycle(_):
            failures = []
            for label, path in choices:
                try:
                    recycle_workbench_batch(workspace, path, move_batch_to_trash)
                except (OSError, ValueError) as exc:
                    failures.append(f"{label}：{exc}")
            return failures

        def finished(failures):
            if failures:
                QMessageBox.warning(self.page, "部分批次未移入回收站", "\n".join(failures))
            self.refresh_batches()

        self.busy_job(recycle, finished)

    def refresh_batches(self):
        if self.busy or self.confirming:
            return
        old = self.batch.currentData()
        old_path = old[0] if old else None
        previous_run = self.run.currentData()
        workspace = self.window.workspace

        def read(stop):
            choices = list_batch_choices(workspace)
            if stop.is_set():
                return None
            chosen = next((choice for choice in choices if choice[0] == old_path), choices[0] if choices else None)
            history = self.read_history(chosen[0], previous_run if chosen[0] == old_path else None) if chosen else None
            return choices, history

        def loaded(value):
            choices, history = value
            self.refresh_batch_choices(choices=choices)
            self.select_batch(history=history)

        self.start_load("正在加载批次与运行历史…", read, loaded)

    def start_load(self, message, function, apply):
        if self.load_stop:
            self.load_stop.set()
        self.load_generation += 1
        generation = self.load_generation
        self.loading, self.load_ready = True, False
        self.status.setText(message)
        self.update_buttons()

        def complete(value):
            if generation != self.load_generation or value is None:
                return
            self.load_stop = None
            self.loading, self.load_ready = False, True
            self.status.setText("")
            try:
                apply(value)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                failed(str(exc))
            finally:
                self.update_buttons()

        def failed(message):
            if generation != self.load_generation:
                return
            self.load_stop = None
            self.loading, self.load_ready = False, False
            self.status.setText(f"加载批次失败：{message}。请刷新重试。")
            self.update_buttons()

        self.load_stop = self.window.run_job(function, complete, failed)
        if self.load_stop is None:
            failed("窗口正在关闭")

    def leave_page(self):
        self.load_generation += 1
        if self.load_stop:
            self.load_stop.set()
            self.load_stop = None
        self.loading = False
        self.cancel_thumbnails()
        if not self.busy:
            self.load_ready = False
            self.update_buttons()

    @staticmethod
    def read_history(path, run_id=None):
        history = list_workbench_runs(path)
        submitted = previously_submitted_ids(path)
        status = run_status(path, run_id) if run_id and any(row["run_id"] == run_id for row in history) else None
        return history, submitted, status

    def refresh_batch_choices(self, *, preserve_missing=False, choices=None):
        old = self.batch.currentData()
        try:
            if choices is None:
                choices = list_batch_choices(self.window.workspace)
        except (OSError, ValueError) as exc:
            self.status.setText(str(exc))
            return
        if preserve_missing and old and not any(path == old[0] for path, _, _, _ in choices):
            return
        blocked = self.batch.blockSignals(True)
        try:
            self.batch.clear()
            previous_group = None
            for path, candidate, label, group in choices:
                if previous_group is not None and previous_group != group:
                    self.batch.insertSeparator(self.batch.count())
                self.batch.addItem(label, (path, candidate))
                self.batch.setItemData(self.batch.count() - 1, f"{label}\n{path.name}", Qt.ItemDataRole.ToolTipRole)
                previous_group = group
            if old:
                for index in range(self.batch.count()):
                    if (choice := self.batch.itemData(index)) and choice[0] == old[0]:
                        self.batch.setCurrentIndex(index)
                        break
        finally:
            self.batch.blockSignals(blocked)

    def select_batch(self, *_args, history=None):
        self.batch.setToolTip(self.batch.currentText())
        self.cancel_thumbnails()
        self.close_task_detail()
        self.tasks.setRowCount(0)
        self.rows = {}
        self.task_data, self.task_states, self.task_details = {}, {}, {}
        selected = self.batch.currentData()
        previous = self.shown_batch
        self.shown_batch = selected[0] if selected else None
        self.group_filter.blockSignals(True)
        old_group = self.group_filter.currentData() if previous == self.shown_batch else None
        self.group_filter.clear()
        self.group_filter.addItem("全部任务组", None)
        group_names = {}
        if selected:
            unchecked = self.unchecked.get(self.shown_batch, set())
            tasks = selected[1]["selected"]
            self.tasks.setUpdatesEnabled(False)
            self.tasks.blockSignals(True)
            self.tasks.setRowCount(len(tasks))
            for row, task in enumerate(tasks):
                task_id = task["id"]
                kind = task.get("group_kind", "edit")
                group_name = task.get("group_name") or GROUP_KINDS.get(kind, kind)
                group_id = task.get("group_id") or kind
                group_names[group_id] = group_name
                self.task_data[task_id] = task
                self.task_states[task_id] = "pending"
                marker = QTableWidgetItem()
                marker.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
                marker.setCheckState(Qt.CheckState.Unchecked if task_id in unchecked else Qt.CheckState.Checked)
                self.tasks.setItem(row, 0, marker)
                name = QTableWidgetItem(task.get("name") or task_id)
                name.setData(Qt.ItemDataRole.UserRole, task_id)
                name.setToolTip(task_id)
                self.tasks.setItem(row, TASK, name)
                relative = task.get("path")
                shared_reference = task.get("reference_path")
                if shared_reference:
                    reference = QTableWidgetItem(f"{Path(shared_reference).name}（共用） · {relative}")
                    reference.setToolTip(f"原图：{relative}\n共用参考图：{shared_reference}")
                else:
                    reference = QTableWidgetItem(relative or "无需参考图")
                if relative and not shared_reference:
                    reference.setToolTip(relative)
                self.tasks.setItem(row, REFERENCE, reference)
                self.tasks.setItem(row, GROUP, QTableWidgetItem(group_name))
                output = QTableWidgetItem()
                output.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.tasks.setItem(row, OUTPUTS, output)
                self.rows[task_id] = row
            self.tasks.blockSignals(False)
            self.tasks.setUpdatesEnabled(True)
        for group, label in group_names.items():
            self.group_filter.addItem(label, group)
        self.group_filter.setCurrentIndex(max(0, self.group_filter.findData(old_group)))
        self.group_filter.blockSignals(False)
        if previous != self.shown_batch:
            jobs = selected[1]["selected"] if selected else []
            self._parameter_selection.clear()
            self._values = dict.fromkeys(PARAMETER_FIELDS)
            self._legacy_fields = {key for key in PARAMETER_FIELDS
                                   if any((job.get("params") or {}).get(key) is not None for job in jobs)}
            if "n" in self._legacy_fields:
                self._values["n"] = _INHERIT
            self.background.blockSignals(True)
            self.background.setChecked(False)
            self.background.blockSignals(False)
            self.refresh_parameters()
        def finish(value):
            self.refresh_runs(loaded=value)
            if selected:
                self.load_thumbnails(selected[1])
            if selected and self.gateway_batch != selected[0] and not self.window.smoke:
                self.discover_selected_gateway()
                self.gateway_batch = selected[0]
            elif not selected:
                self.gateway_batch = None

        if selected and history is None and not self.window.smoke:
            self.last = None
            self.past_ids.clear()
            path, prev_run = selected[0], self.run.currentData() if previous == self.shown_batch else None
            self.start_load("正在读取该批次的运行历史…", lambda _: self.read_history(path, prev_run), finish)
        else:
            self.load_ready = True
            finish(history)

    def discover_selected_gateway(self):
        latest = self.history[0] if self.history else {}
        saved_endpoint = (latest.get("scheduler") or {}).get("endpoint")
        if saved_endpoint and saved_endpoint != self.endpoint.text().strip():
            self.allow_environment_key = bool(self.environment_endpoint and
                                              saved_endpoint.rstrip("/") == self.environment_endpoint.rstrip("/"))
            self.endpoint.setText(saved_endpoint)
        self.discover()

    def cancel_thumbnails(self):
        self.thumbnail_generation += 1
        if self.thumbnail_job:
            self.thumbnail_job.set()
            self.thumbnail_job = None
        self.reference_progress.hide()

    def load_thumbnails(self, candidate):
        if not candidate.get("source_dir"):
            return
        references = {}
        visible = []
        for task_id, row in self.rows.items():
            if relative := self.task_data[task_id].get("path"):
                references.setdefault(relative, []).append(task_id)
                if not self.tasks.isRowHidden(row):
                    visible.append(relative)
        ordered = tuple(dict.fromkeys([*visible, *references]))
        if not ordered:
            return
        generation = self.thumbnail_generation
        queue = self.thumbnail_updates
        total = len(ordered)
        self.reference_progress.setText(f"已读取 0 / {total} 张参考图")
        self.reference_progress.show()

        def read(stop):
            unreadable = 0
            for processed, relative in enumerate(ordered, 1):
                if stop.is_set():
                    break
                image = self.thumbnail(candidate, relative)
                if image is None:
                    unreadable += 1
                if not stop.is_set():
                    queue.put((generation, references[relative], image, processed, total, unreadable))

        def done(_):
            if generation == self.thumbnail_generation:
                self.thumbnail_job = None
                self.apply_thumbnails()

        def failed(_):
            done(None)
            if generation == self.thumbnail_generation:
                self.reference_progress.setText("部分参考图缩略图读取失败")

        self.thumbnail_job = self.window.run_job(read, done, failed)

    def apply_thumbnails(self):
        locked = self.tasks.blockSignals(True)
        try:
            for _ in range(72):
                try:
                    generation, ids, image, processed, total, unreadable = self.thumbnail_updates.get_nowait()
                except Empty:
                    break
                if generation != self.thumbnail_generation:
                    continue
                if image is not None:
                    icon = QIcon(QPixmap.fromImage(image))
                    for task_id in ids:
                        if (row := self.rows.get(task_id)) is not None:
                            self.tasks.item(row, REFERENCE).setIcon(icon)
                if processed == total or processed % 4 == 0:
                    message = (f"已读取 {processed} / {total} 张参考图" if not unreadable else
                               f"已检查 {processed} / {total} 张参考图 · {unreadable} 张无法预览")
                    self.reference_progress.setText(message)
        finally:
            self.tasks.blockSignals(locked)

    @staticmethod
    def thumbnail(candidate, relative):
        if not candidate.get("source_dir"):
            return None
        root = Path(candidate["source_dir"])
        path = root / relative
        try:
            path.resolve().relative_to(root.resolve())
        except (OSError, ValueError, RuntimeError):
            return None
        reader = QImageReader(str(path))
        size = reader.size()
        if not size.isValid():
            return None
        reader.setScaledSize(size.scaled(36, 28, Qt.AspectRatioMode.KeepAspectRatio))
        image = reader.read()
        return None if image.isNull() else image

    def refresh_runs(self, run_id=None, *, loaded=None):
        old = run_id or self.run.currentData()
        self.run.blockSignals(True)
        self.run.clear()
        self.run.addItem("新运行", None)
        selected = self.batch.currentData()
        self.history = []
        self.past_ids = set()
        if selected:
            if loaded is None:
                self.history = list_workbench_runs(selected[0])
                self.past_ids = previously_submitted_ids(selected[0])
            else:
                self.history, self.past_ids, _ = loaded
            for run in self.history:
                source_id = (run.get("scheduler") or {}).get("source_run_id")
                suffix = f" · 重跑自 {source_id[:8]}" if isinstance(source_id, str) else ""
                self.run.addItem(f'{run["run_id"][:8]} · {run["model"]}{suffix}', run["run_id"])
        self.run.setCurrentIndex(max(0, self.run.findData(old)))
        self.run.blockSignals(False)
        self.show_run(loaded[2] if loaded else None)

    def select_run(self, *_):
        selected, run_id = self.batch.currentData(), self.run.currentData()
        if not selected or not run_id or self.window.smoke:
            self.show_run()
            return
        path = selected[0]
        self.start_load("正在读取运行状态…", lambda _: run_status(path, run_id), self.show_run)

    def show_run(self, loaded_status=None):
        if self.busy:
            return
        self.close_task_detail()
        selected, run_id = self.batch.currentData(), self.run.currentData()
        for task_id, row in self.rows.items():
            state = "historical" if task_id in self.past_ids else "pending"
            self.task_states[task_id] = state
            self.tasks.setItem(row, STATUS, QTableWidgetItem("已有运行" if state == "historical" else STATE[state]))
            self.tasks.setItem(row, DETAIL, QTableWidgetItem(""))
        if (self.shown_batch, run_id) != self.review_source:
            self.set_review_rows((), source=(self.shown_batch, run_id))
            self.review_note.setText("检测后在这里列出未解决项。" if run_id else "先选择历史运行，再检测本地回图。")
        self.task_details = {}
        self.last = None
        self.details.clear()
        self.details.hide()
        if selected and run_id:
            try:
                self.show_status(loaded_status if isinstance(loaded_status, dict) else run_status(selected[0], run_id))
            except (OSError, ValueError, KeyError) as exc:
                self.status.setText(f"无法读取运行：{exc}")
        self.update_buttons()
        self.apply_filters()

    def update_buttons(self):
        enabled = not (self.busy or self.confirming or self.loading)
        selected = self.batch.currentData() is not None
        self.manage_batch.setEnabled(enabled and selected and self.load_ready)
        ready = selected and self.catalog is not None and self.model.currentIndex() >= 0
        for widget in (self.batch, self.reload, self.endpoint, self.key, self.model,
                       self.limit, self.run, self.all, self.none, self.connection, self.parameter_button,
                       self.search, self.group_filter, self.status_filter, self.clear_filters, self.history_button):
            widget.setEnabled(enabled)
        has_model = self.catalog is not None and self.model.currentIndex() >= 0
        self.parameter_panel.setEnabled(enabled)
        self.background.setEnabled(enabled and has_model and (not self._background_unavailable
                                                               or self.background.isChecked()))
        for combo in self.parameters.values():
            combo.setEnabled(enabled and has_model and combo.count() > 1)
        self.sync_task_flags()
        self.fetch.setEnabled(enabled)
        can_preview = bool(enabled and self.load_ready and ready and self.selected_ids())
        self.check.setEnabled(can_preview)
        self.send.setEnabled(can_preview)
        can_stop = self.stop is not None and not self.stop.is_set()
        self.pause.setEnabled(can_stop and not self.automating)
        self.footer_pause.setVisible(self.stop is not None and not self.automating)
        self.footer_pause.setEnabled(self.pause.isEnabled())
        self.footer_pause.setText("暂停" if can_stop else "正在暂停…")
        counts = (getattr(self, "last", None) or {}).get("counts", {})
        historical = self.load_ready and selected and self.run.currentData() is not None
        self.resume.setEnabled(enabled and historical and any(
            counts.get(state) for state in ("pending", "retry_pending", "blocked", "sending")))
        self.footer_resume.setEnabled(self.resume.isEnabled())
        self.footer_resume.setVisible(self.resume.isEnabled() and (
            (getattr(self, "last", None) or {}).get("scheduler", {}).get("state") == "paused"
            or bool(counts.get("retry_pending"))))
        reviewable = bool(counts.get("uncertain") or counts.get("failed") or counts.get("blocked"))
        self.review_uncertain.setEnabled(enabled and historical and reviewable)
        self.retry_uncertain.setEnabled(enabled and historical and bool(self.selected_uncertain_ids()))
        self.auto_retry.setEnabled(enabled and historical and (reviewable or bool(self.review_items)))
        active = self.busy and self.active_run_id is not None and not self.automating
        self.max_rounds.setEnabled(enabled or active)
        self.auto_requeue.setEnabled(enabled or active)
        latest = historical and self.history and self.history[0]["run_id"] == self.run.currentData()
        queue_source = self.active_run_id if active else self.run.currentData() if enabled and latest else None
        self.requeue_selected.setEnabled(bool(queue_source and self.review_source == (self.shown_batch, queue_source)
                                              and self.selected_requeue_ids()))
        self.stop_auto.setVisible(self.automating)
        self.stop_auto.setEnabled(can_stop)
        self.review_table.setEnabled(enabled or active)
        self.timing.setEnabled(enabled and selected)

    def sync_task_flags(self):
        previous = self.tasks.blockSignals(True)
        historical_checks = self.checked_history.get(self.shown_batch, set())
        try:
            for task_id, row in self.rows.items():
                item = self.tasks.item(row, CHECK)
                historical = task_id in self.past_ids
                flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                if not (self.busy or self.confirming or self.loading):
                    flags |= Qt.ItemFlag.ItemIsUserCheckable
                if flags != item.flags():
                    item.setFlags(flags)
                if historical:
                    state = Qt.CheckState.Checked if task_id in historical_checks else Qt.CheckState.Unchecked
                    if item.checkState() != state:
                        item.setCheckState(state)
                hint = "已有运行的任务不计入新运行。续跑和重跑仍使用原入口。" if historical else ""
                if item.toolTip() != hint:
                    item.setToolTip(hint)
        finally:
            self.tasks.blockSignals(previous)

    def apply_filters(self, *_):
        terms = self.search.text().casefold().split()
        group, state = self.group_filter.currentData(), self.status_filter.currentData()
        for task_id, row in self.rows.items():
            task = self.task_data[task_id]
            searchable = " ".join((task_id, task.get("name") or "", task.get("path") or "",
                                   task.get("reference_path") or "", task.get("group_name") or "")).casefold()
            hidden = (not all(term in searchable for term in terms)
                      or (group is not None and group != (task.get("group_id") or task.get("group_kind", "edit")))
                      or (state is not None and state != self.task_states[task_id]))
            self.tasks.setRowHidden(row, hidden)
        if self.expanded_task and self.tasks.isRowHidden(self.rows[self.expanded_task]):
            self.close_task_detail()
        self.update_selection_note()

    def update_selection_note(self):
        visible = sum(not self.tasks.isRowHidden(row) for row in self.rows.values())
        selected = self.selected_ids()
        checked = self.checked_task_ids()
        hidden = self.hidden_selected_count(checked)
        historical = len(checked) - len(selected)
        estimate = self.estimated_images(selected)
        selection = f"已勾选 {len(checked)} 项"
        history_note = f" · 历史 {historical} 项不计入新运行" if historical else ""
        self.selection_note.setText(f"{selection}　预计回图 {estimate} 张{history_note}"
                                    + (f"　·　其中 {hidden} 项因筛选隐藏" if hidden else ""))
        self.filter_note.setText(f"当前筛选 {visible} 项 · 全选仅作用于当前筛选结果")
        self.check_note.setText(selection + (f" · 历史 {historical} 项" if historical else "")
                                + (f" · 隐藏 {hidden} 项" if hidden else ""))
        self.preview_filter_note.setText(self.filter_note.text())
        hidden_in_run = self.hidden_selected_count(selected)
        self.preview_check_note.setText(f"本次发送 {len(selected)} 项" +
                                        (f" · 隐藏 {hidden_in_run} 项" if hidden_in_run else ""))
        selectable = [task for task, row in self.rows.items()
                      if not self.tasks.isRowHidden(row)]
        checked = set(checked)
        self.tasks.horizontalHeaderItem(CHECK).setText(
            "☑" if selectable and checked.issuperset(selectable) else "◩" if checked.intersection(selectable) else "☐")
        groups = self.group_filter.count() - 1
        total = len(self.rows)
        self.batch_totals.setText(f"{groups} 个任务组 · {total} 请求 · 预计 {self.estimated_images(self.rows)} 张")
        for task_id, row in self.rows.items():
            cell = self.tasks.item(row, OUTPUTS)
            if cell is not None:
                cell.setText(str(self.estimated_images((task_id,))))

    def estimated_images(self, ids):
        def count(item):
            value = self._parameter_selection.get("n") or self._values.get("n")
            if value == _INHERIT:
                value = (item.get("params") or {}).get("n", 1)
            return value if type(value) is int and value > 0 else 1

        return sum(count(self.task_data[task_id]) for task_id in ids)

    def mark_tasks(self, state):
        if self.busy or self.confirming or self.loading or self.shown_batch is None:
            return
        previous = self.tasks.blockSignals(True)
        try:
            for task_id, row in self.rows.items():
                if self.tasks.isRowHidden(row):
                    continue
                self.tasks.item(row, CHECK).setCheckState(state)
                self.remember_task_check(task_id, state == Qt.CheckState.Checked)
        finally:
            self.tasks.blockSignals(previous)
        self.invalidate_check()

    def remember_selection(self, item):
        if self.shown_batch is None or item.column() != 0:
            return
        task = self.tasks.item(item.row(), 1)
        if task is None:
            return
        task_id = task.data(Qt.ItemDataRole.UserRole)
        if task_id is None:
            return
        self.remember_task_check(task_id, item.checkState() == Qt.CheckState.Checked)
        self.invalidate_check()

    def remember_task_check(self, task_id, checked):
        historical = task_id in self.past_ids
        state = (self.checked_history if historical else self.unchecked).setdefault(self.shown_batch, set())
        if checked == historical:
            state.add(task_id)
        else:
            state.discard(task_id)

    def invalidate_check(self):
        self.details.clear()
        self.details.setVisible(False)
        self.local_check_state.setText("本地参数检查：未检查")
        self.close_task_detail()
        self.update_selection_note()
        self.update_buttons()

    def forget_catalog(self):
        self.catalog = self.gateway = None
        self.set_gateway_state(False)
        self.model_list_state.setText("模型列表未更新")
        self.model.clear()
        self.refresh_parameters()

    def change_parameter(self, field):
        self._values[field] = self.parameters[field].currentData()
        for panel_field, raw_field in PANEL_RAW_FIELDS.items():
            if raw_field == field:
                self._parameter_selection.pop(panel_field, None)
        self.refresh_parameters()

    def change_old_background(self, checked):
        self.select_panel_value("background", "transparent" if checked else "default")

    def select_panel_value(self, field, value):
        if pair := self.parameter_panel.pairs.get((field, value)):
            self._parameter_selection[pair[0]] = pair[1]
        if value == "default":
            self._parameter_selection.pop(field, None)
        else:
            self._parameter_selection[field] = value
        raw = PANEL_RAW_FIELDS.get(field)
        if raw is not None:
            self._values[raw] = None
        if field == "background":
            self.background.blockSignals(True)
            self.background.setChecked(value == "transparent")
            self.background.blockSignals(False)
        self.refresh_parameters()

    def run_params(self):
        return {key: value for key, value in self._values.items() if value != _INHERIT}

    def parameter_arguments(self):
        selection = {key: value for key, value in self._parameter_selection.items() if key != "background"}
        return {"run_params": self.run_params(),
                "parameter_selection": selection,
                "inherit_fields": tuple(sorted(key for key, value in self._values.items() if value == _INHERIT))}

    def refresh_parameters(self, *_):
        model = self.model_id()
        catalog = self.catalog
        effective_background = self._parameter_selection.get("background", "default")
        self._supports_edit = True
        has_model = catalog is not None and model in catalog.models
        chosen = {key: value for key, value in self.run_params().items() if value is not None}
        if effective_background != "default":
            chosen["background"] = effective_background
        options = parameter_options(catalog, model, chosen) if has_model else dict.fromkeys(
            (*PARAMETER_FIELDS, "background"))
        self._background_unavailable = options["background"] == []
        gateway_row = None
        if has_model:
            gateway_row = dict(catalog.models[model])
            if self.gateway is not None:
                gateway_row["endpoint"] = self.gateway.endpoint
            if catalog.route_alias is not None:
                gateway_row["route_alias"] = catalog.route_alias
        self.parameter_panel.refresh(model, self._parameter_selection, self._values, gateway_row)
        self.background.setText("请求透明背景（模型不支持）" if self._background_unavailable else "请求透明背景")
        unknown, conflicts = [], []
        for key, combo in self.parameters.items():
            current, available = self._values[key], options[key]
            old = combo.blockSignals(True)
            combo.clear()
            combo.addItem("网关默认", None)
            if key in self._legacy_fields:
                combo.addItem("沿用冻结参数", _INHERIT)
                if current == _INHERIT:
                    combo.setCurrentIndex(combo.count() - 1)
            for value in available or []:
                combo.addItem(str(value), value)
            if current is not None and current != _INHERIT:
                if combo.findData(current) < 0:
                    suffix = "未验证" if available is None else "不兼容"
                    combo.addItem(f"{current}（{suffix}）", current)
                    if available is not None:
                        conflicts.append(PARAMETER_LABELS[key])
                combo.setCurrentIndex(combo.findData(current))
            if available is None:
                unknown.append(PARAMETER_LABELS[key])
                combo.setToolTip("网关未声明此参数，默认由网关处理。")
            elif not available:
                combo.setToolTip("没有适用于当前模型和参数组合的可选值。")
            else:
                combo.setToolTip("")
            combo.blockSignals(old)
        if options["background"] is None:
            unknown.append("透明背景")
        if not has_model:
            text = "请先刷新并选择模型。"
        else:
            self._supports_edit = supports_operation(catalog, model, "edit") is not False
            notes = []
            if not self._supports_edit:
                notes.append("该模型不支持原图编辑，请改选模型。")
            if self._background_unavailable and effective_background == "transparent":
                conflicts.append("透明背景")
            if conflicts:
                notes.append("请重新选择：" + "、".join(conflicts) + "。")
            if unknown:
                notes.append("能力未验证：" + "、".join(unknown) + "。发送预览会提示。")
            if effective_background == "transparent" and not self._background_unavailable:
                notes.append("透明效果以回图检测为准。")
            text = " ".join(notes) or "下拉选项根据当前模型的能力声明显示。"
        self.capability_note.setText(text)
        self.refresh_quick_parameters()
        summary = [self.quick_parameters[field].currentText() for field in ("size", "output_format", "quality")
                   if self.quick_parameters[field].currentIndex() > 0]
        self.parameter_button.setText(" · ".join(summary) or "网关默认")
        self.invalidate_check()

    def gateway_address_changed(self):
        self.key.clear()
        self.key.setReadOnly(False)
        self.forget_catalog()

    def approve_typed_endpoint(self, _):
        self.allow_environment_key = True

    def clear_codex_key(self):
        if self.key.isReadOnly():
            self.key.clear()
            self.key.setReadOnly(False)

    def gateway_config(self):
        environment_key = os.environ.get("BATCH_IMAGE_API_KEY", "") if self.allow_environment_key else ""
        return Gateway(self.endpoint.text().strip(), self.key.text() or environment_key)

    def set_gateway_state(self, connected):
        self.gateway_state.setProperty("connected", connected)
        self.gateway_state.setText("● 网关已连接" if connected else "○ 网关未连接")
        self.gateway_state.style().unpolish(self.gateway_state)
        self.gateway_state.style().polish(self.gateway_state)
        self.connection.setText("连接设置  已回填" if self.endpoint.text().strip() else "连接设置")

    def busy_job(self, function, success, *, pausable=False):
        self.busy = True
        def finished(value):
            self.busy, self.stop = False, None
            self.automating = False
            self.drain_events()
            self.active_run_id = None
            success(value)
            self.update_buttons()

        def failed(message):
            self.busy, self.stop = False, None
            if self.automating:
                self.review_note.setText("自动重跑中止。查看提交状态了解原因。")
            self.automating = False
            self.drain_events()
            self.active_run_id = None
            self.deferred_retries.clear()
            self.status.setText(message)
            self.update_buttons()

        stop = self.window.run_job(function, finished, failed)
        if stop is None:
            self.busy = False
            self.automating = False
        self.stop = stop if pausable else None
        self.update_buttons()

    def discover(self):
        last_model = self.model_id()
        self.forget_catalog()
        endpoint = self.endpoint.text().strip()
        try:
            if not endpoint or is_local_codex_gateway(endpoint):
                endpoint, api_key = load_codex_gateway_config()
                self.endpoint.setText(endpoint)
                self.key.setText(api_key)
                self.key.setReadOnly(True)
            gateway = self.gateway_config()
        except ValueError as exc:
            self.clear_codex_key()
            self.status.setText(str(exc))
            return
        self.status.setText("正在读取网关模型…")

        def update(catalog):
            self.gateway, self.catalog = gateway, catalog
            previous = self.model.blockSignals(True)
            is_codex = catalog.source == "codex_plus_plus"
            selection = catalog.image_selection
            try:
                for model in catalog.models:
                    label = f"{selection[1]} · {model}" if selection and model == selection[2] else model
                    self.model.addItem(label, model)
                if is_codex:
                    self.model.setCurrentIndex(self.model.findData(selection[2]) if selection else -1)
                elif last_model in catalog.models:
                    self.model.setCurrentIndex(self.model.findData(last_model))
            finally:
                self.model.blockSignals(previous)
            self.update_model_tooltip()
            self.refresh_parameters()
            self.model_list_state.setText("模型列表已更新")
            self.set_gateway_state(True)
            if is_codex:
                if selection and self.model.currentIndex() >= 0:
                    message = f"已同步 Codex++ 生图设置：{selection[1]} · {selection[2]}"
                elif catalog.models:
                    message = "未匹配到 Codex++ 当前生图设置，请核对「Agent 接入」或手动选择模型。"
                else:
                    message = "Codex++ 当前供应商池没有可选生图模型，请核对「Agent 接入」的配置。"
            else:
                message = f"已读取 {len(catalog.models)} 个模型。" if catalog.models else "网关未返回可选模型，请刷新。"
            self.status.setText(message)

        self.busy_job(lambda stop: gateway.discover(), update)

    def model_id(self):
        return self.model.currentData() or self.model.currentText()

    def update_model_tooltip(self, *_):
        self.model.setToolTip(self.model.currentText())

    def settings(self):
        return self.model_id(), self._parameter_selection.get("background", "default")

    def checked_task_ids(self):
        return [task_id for task_id, row in self.rows.items()
                if self.tasks.item(row, CHECK).checkState() == Qt.CheckState.Checked]

    def selected_ids(self):
        return [task_id for task_id in self.checked_task_ids() if task_id not in self.past_ids]

    def hidden_selected_count(self, ids=None):
        return sum(self.tasks.isRowHidden(self.rows[task_id]) for task_id in (self.selected_ids() if ids is None else ids))

    def checked_review_ids(self):
        return [item.data(Qt.ItemDataRole.UserRole) for index in range(self.review_table.rowCount())
                if (item := self.review_table.item(index, 0)).checkState() == Qt.CheckState.Checked]

    def selected_uncertain_ids(self):
        return [task_id for task_id in self.checked_review_ids()
                if self.review_items[task_id].get("manual_retryable", True)]

    def refresh_retry_policy(self, *_):
        self.retry_inbox.set_policy(self.auto_requeue.isChecked(), self.max_rounds.value())
        self.update_buttons()

    def selected_requeue_ids(self):
        return [item for item in self.checked_review_ids()
                if self.review_items[item].get("retry_eligible", self.review_items[item].get("retryable", False))
                and self.review_items[item].get("retry_count", 0) < self.max_rounds.value()]

    def queue_selected_retries(self):
        ids = self.selected_requeue_ids()
        if not ids or not self.requeue_selected.isEnabled():
            return
        batch, run_id = self.review_source
        if self.busy:
            if not self.retry_inbox.enqueue(run_id, ids):
                waiting = self.deferred_retries.setdefault(run_id, {})
                waiting.update(dict.fromkeys(ids))
            self.review_note.setText(f"正在核对并加入队列：{len(ids)} 项")
            return
        limit = self.max_rounds.value()

        def queued(result):
            self.show_status(result)
            self.update_buttons()
            self.review_note.setText(f"已加入当前队列 {len(ids)} 项，继续此运行时发送。")

        self.busy_job(lambda _: queue_run_retry(batch, run_id, ids, max_retries=limit), queued)

    @staticmethod
    def review_row_from_status(item):
        state = item.get("state")
        if item.get("superseded") or state not in {"uncertain", "failed", "blocked"}:
            return None
        reason = item.get("reason", "")
        retryable = bool(item.get("retry_eligible"))
        if retryable:
            tag = "请求失败 · 可重试"
        elif reason in {"output_io_error", "input_unavailable_or_changed", "parameter_rejected", "request_rejected"}:
            tag = "不自动重发"
        else:
            tag = "接单不明 · 需确认" if reason in {
                "no_confirmed_response", "previous_process_interrupted", "unexpected_http_status", "rate_limited"
            } else "需人工确认"
        return {**item, "retryable": retryable, "tag": tag,
                "manual_retryable": state != "blocked",
                "message": item.get("message") or REASONS.get(reason, reason)}

    def set_review_rows(self, rows, *, source):
        checked = set(self.checked_review_ids()) if self.review_source == source else set()
        self.review_source = source
        self.review_items = {}
        self.review_table.blockSignals(True)
        try:
            self.review_table.setRowCount(0)
            for item in rows:
                if (item.get("state") == "done"
                        or (item.get("expected_images", 0) > 0
                            and item.get("valid_images", 0) >= item["expected_images"])):
                    continue
                task_id = item["id"]
                self.review_items[task_id] = item
                row = self.review_table.rowCount()
                self.review_table.insertRow(row)
                marker = QTableWidgetItem()
                marker.setData(Qt.ItemDataRole.UserRole, task_id)
                marker.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable)
                marker.setCheckState(Qt.CheckState.Checked if task_id in checked else Qt.CheckState.Unchecked)
                self.review_table.setItem(row, 0, marker)
                task = self.task_data.get(task_id, {})
                self.review_table.setRowHeight(row, 47)
                name = QTableWidgetItem(task.get("name") or task_id)
                name.setData(Qt.ItemDataRole.UserRole, item.get("message") or "")
                self.review_table.setItem(row, 1, name)
                tag = item.get("tag") or ("可重试" if item.get("retryable") else "需人工确认"
                                          if item.get("manual_retryable", True) else "不自动重发")
                cell = QTableWidgetItem(tag)
                cell.setForeground(QColor("#c8bcfa" if item.get("retryable") else "#efc589"))
                cell.setToolTip(item.get("message", ""))
                self.review_table.setItem(row, 2, cell)
                self.review_table.item(row, 1).setToolTip(item.get("message", ""))
        finally:
            self.review_table.blockSignals(False)
        self.review_badge.setText(f"{len(self.review_items)} 项")
        self.update_buttons()

    def inspect_uncertain(self):
        from batch_image.uncertain_review import review_uncertain

        batch, run_id = self.batch.currentData()[0], self.run.currentData()
        self.status.setText("正在检查待核查任务的本地回图…")

        def done(report):
            self.show_run()
            self.set_review_rows(report["rows"], source=(self.shown_batch, run_id))
            self.status.setText(f"已检查 {len(report['rows'])} 项 · 确认成功 {report['promoted']} 项 · "
                                f"仍待核查 {report['remaining']} 项")
            self.review_note.setText(f"仍待核查 {len(self.review_items)} 项 · 默认不勾选。"
                                     "自动模式只重试明确可重试的失败。")
            self.details.setPlainText("\n".join(
                f"{row['id']} · {row['message']} · 有效回图 {row['valid_images']}/{row['expected_images']}"
                for row in report["rows"]))
            self.details.show()

        self.busy_job(lambda _: review_uncertain(batch, run_id), done)

    def retry_selected_uncertain(self):
        from batch_image.uncertain_review import execute_uncertain_retry, preview_uncertain_retry

        ids = self.selected_uncertain_ids()
        if not ids:
            return
        batch, run_id = self.batch.currentData()[0], self.run.currentData()
        try:
            gateway = self.gateway_config()
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        self.status.setText("正在检查所选待核查任务能否重跑…")

        def confirm(preview):
            if preview["conflicts"]:
                self.details.setPlainText(self.check_lines(preview))
                self.details.show()
                self.status.setText("重跑配置与当前网关能力冲突，请检查明细。")
                return
            message = (f"从原运行 {run_id[:8]} 重跑 {preview['task_count']} 项（预计 {preview['expected_images']} 张）。\n"
                       f"模型：{preview['model']}\n"
                       f"{preview['retry_warning']}")
            answer = QMessageBox.question(self.page, "确认重跑待核查任务", message,
                                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                          QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                self.status.setText("已取消重跑。")
                return
            self.status.setText("正在创建独立重跑记录…")
            self.busy_job(lambda stop: execute_uncertain_retry(batch, preview, gateway, stop_event=stop,
                                                               on_event=self.events.put, retry_inbox=self.retry_inbox),
                          self.run_finished, pausable=True)

        self.busy_job(lambda _: preview_uncertain_retry(batch, run_id, ids, gateway), confirm)

    def start_auto_retry(self):
        from batch_image.auto_retry import execute_auto_retry

        batch, run_id = self.batch.currentData()[0], self.run.currentData()
        if not run_id:
            return
        try:
            gateway = self.gateway_config()
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        rounds = self.max_rounds.value()
        ids = self.checked_review_ids()
        if not ids:
            answer = QMessageBox.question(self.page, "重跑全部可重试项",
                                          f"未勾选任务。是否重跑此运行中全部可安全重试项（最多 {rounds} 轮）？",
                                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                          QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
            ids = None
        self.automating = True
        self.review_note.setText(f"自动重跑已启动 · 最多 {rounds} 轮。每轮先检查本地回图。")
        self.status.setText("正在核查可重试项…")

        def done(result):
            if status := result.get("status"):
                self.run_finished(status)
            state = "已停止" if result.get("stopped") else "已结束"
            self.review_note.setText(f"自动重跑{state} · 已执行 {result['rounds']} 轮。")
            self.status.setText(self.review_note.text())

        self.busy_job(lambda stop: execute_auto_retry(batch, run_id, gateway, max_rounds=rounds,
                                                      selected_ids=ids, stop_event=stop, on_event=self.events.put),
                      done, pausable=True)

    @staticmethod
    def timing_lines(title, record):
        if record is None:
            return f"{title}：没有用时记录。"
        if record.get("coverage") == "missing":
            return f"{title}：有历史运行，但没有可用的计时。"
        if record.get("coverage") == "legacy":
            recent = record.get("legacy_performance") or {}
            wall = recent.get("wall_seconds")
            saved = recent.get("saved_images")
            detail = f"\n旧版最近一次调度：{wall:.2f} 秒" if isinstance(wall, (int, float)) else ""
            if isinstance(saved, int):
                detail += f" · 保存 {saved} 张"
            return f"{title}：旧版只留有部分记录，无法计算完整历时和单张平均。{detail}"
        def stamp(value):
            if not value:
                return "未记录"
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M:%S")

        lines = [title, f"开始：{stamp(record.get('started_at'))}　结束：{stamp(record.get('ended_at'))}"]
        if record.get("coverage") == "partial":
            lines.append("仅统计已记录时段；部分旧运行或早期时段缺少计时。")
        for label, field in (("单张平均用时", "avg_image_seconds"), ("总历时", "elapsed_seconds"),
                             ("实际运行", "active_seconds"), ("暂停等待", "paused_seconds"),
                             ("限流冷却", "cooldown_seconds"), ("运行之间间隔", "idle_seconds"),
                             ("无法细分的间隔", "unobserved_seconds")):
            value = record.get(field)
            if field in record:
                lines.append(f"{label}：{value:.2f} 秒" if isinstance(value, (int, float)) else f"{label}：未记录")
        lines.append(f"已保存 {record.get('output_images', 0)} 张图，计入平均 {record.get('timed_output_images', 0)} 张。")
        if record.get("avg_image_basis"):
            lines.append(record["avg_image_basis"])
        return "\n".join(lines)

    def show_timing(self):
        from batch_image.timing import read_batch_timing, read_run_timing

        batch, run_id = self.batch.currentData()[0], self.run.currentData()
        run = batch / "runs" / run_id if run_id else None

        def read(_):
            return read_batch_timing(batch), read_run_timing(run) if run else None

        def show(records):
            batch_data, run_data = records
            lines = [self.timing_lines("当前批次", batch_data)]
            if run:
                lines.append(self.timing_lines(f"运行 {run_id[:8]}", run_data))
            box = QMessageBox(self.page)
            box.setWindowTitle("用时记录")
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setText("\n\n".join(lines))
            open_files = box.addButton("打开记录目录", QMessageBox.ButtonRole.ActionRole)
            box.addButton(QMessageBox.StandardButton.Close)
            box.exec()
            if box.clickedButton() == open_files:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(run if run_data is not None else batch)))

        self.busy_job(read, show)

    def check_lines(self, preview):
        states = {"supported": "支持", "conflict": "冲突", "unknown": "未验证", "omitted": "不发送"}
        lines = [self.effective_summary(preview)] if "wire_parameters" in preview else []
        for row in preview.get("checks", ()):
            name = PANEL_LABELS.get(row["field"], FIELDS.get(row["field"], row["field"]))
            reason = row.get("reason")
            note = {
                "jpeg_has_no_alpha": " · JPEG 不支持透明通道",
                "no_compatible_transparent_format": " · 模型没有声明兼容的透明格式",
            }.get(reason, f" · {reason}" if reason and not reason.isascii() else "")
            lines.append(f'{row["id"]} · {name} · {states.get(row["state"], row["state"])} · '
                         f'当前 {row.get("value") if row.get("value") is not None else "未指定"} · '
                         f'声明 {row.get("declared") if row.get("declared") is not None else "无"}' + note)
        return '\n'.join(lines)

    @staticmethod
    def effective_summary(preview):
        groups = [(values, [task_id for task_id, settings in preview.get("wire_by_id", {}).items()
                            if settings == values])
                  for values in preview.get("wire_parameters", [])]
        wire_fields = ("size", "quality", "n", "background", "output_format")
        alternatives = {"size": ("image_size", "aspect_ratio", "area", "width", "height"),
                        "n": ("num_images",)}
        lines = []
        for values, ids in groups:
            actual = " · ".join(f"{key}={value}" for key, value in values.items()) or "无"
            missing = " · ".join(f"{key}：网关默认（不发送）" for key in wire_fields
                                 if key not in values and not any(k in values for k in alternatives.get(key, ())))
            prefix = f"{'、'.join(ids)} · " if ids and len(groups) > 1 else ""
            lines.append(f"{prefix}实际发送参数：{actual}" + (f"\n{missing}" if missing else ""))
        return "\n".join(lines)

    def preview(self, sending):
        if self.loading or not self.load_ready:
            return
        selected = self.batch.currentData()
        ids = self.selected_ids()
        if not selected or not self.gateway or not self.catalog or not ids:
            return
        model, background = self.settings()
        try:
            preview = preview_run(selected[0], ids, self.gateway.endpoint,
                                  self.catalog, model, background, self.limit.value(), require_pilot=False,
                                  **self.parameter_arguments())
        except (OSError, ValueError, TypeError) as exc:
            self.status.setText(str(exc))
            return
        self.details.setPlainText(self.check_lines(preview))
        self.details.setVisible(not sending)
        if sending:
            self.show_preview_task_notes(preview)
        conflict = bool(preview["conflicts"])
        self.local_check_state.setText("本地参数检查：有冲突" if conflict else "本地参数检查：通过")
        self.status.setText("存在不兼容的任务组，不能发送。" if conflict else "预览已生成，本次尚未发送。")
        if sending and self.confirm_send(preview, model, self.hidden_selected_count(ids)) and not conflict:
            gateway = self.gateway
            self.status.setText("正在复核配置，准备提交…")
            self.busy_job(lambda stop: execute_run(selected[0], preview, gateway, stop_event=stop,
                                                 on_event=self.events.put, retry_inbox=self.retry_inbox),
                          self.run_finished, pausable=True)

    def show_preview_task_notes(self, preview):
        reasons = {}
        for state, title in (("conflicts", "不可发送"), ("unknown", "能力未验证")):
            for row in preview.get(state, ()):
                if not isinstance(row, dict) or row.get("id") not in self.rows:
                    continue
                field = row.get("field")
                heading = PANEL_LABELS.get(field, FIELDS.get(field, field or "参数"))
                reason = row.get("reason") or "当前网关未声明此能力"
                message = f"{title} · {heading}：{reason}"
                reasons.setdefault(row["id"], []).append(message)
        for task_id, messages in reasons.items():
            if task_id in self.task_details:
                continue
            self.task_details[task_id] = "\n".join(dict.fromkeys(messages))
            if task_id != self.expanded_task:
                self.tasks.setItem(self.rows[task_id], DETAIL, QTableWidgetItem("展开"))

    def confirm_send(self, preview, model, hidden):
        panel = SendPreview(self.side)
        panel.setObjectName("sendPreview")
        panel.setStyleSheet("QFrame#sendPreview { background-color: #181a21; }")
        panel.setAccessibleName("发送预览")
        panel.setMinimumWidth(301)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(13, 12, 13, 13)
        layout.setSpacing(6)
        top = QHBoxLayout()
        top.addWidget(self.section_label("发送预览"))
        top.addStretch(1)
        close = QPushButton("×")
        close.setObjectName("submitTextButton")
        close.setAccessibleName("关闭发送预览")
        top.addWidget(close)
        layout.addLayout(top)
        summary = QLabel(f"{self.batch.currentText()}　|　本次尚未发送")
        summary.setTextFormat(Qt.TextFormat.PlainText)
        summary.setObjectName("muted")
        summary.setWordWrap(True)
        layout.addWidget(summary)
        totals = QFrame()
        totals.setObjectName("previewTotals")
        totals_layout = QHBoxLayout(totals)
        totals_layout.setContentsMargins(8, 5, 8, 5)
        for number, label in ((len(preview.get("groups", ())), "任务组"),
                              (preview["task_count"], "请求数"), (preview["expected_images"], "预计回图")):
            group_layout = QVBoxLayout()
            group_layout.setSpacing(1)
            value = QLabel(str(number))
            value.setObjectName("previewValue")
            value.setAlignment(Qt.AlignmentFlag.AlignCenter)
            caption = QLabel(label)
            caption.setObjectName("muted")
            caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
            group_layout.addWidget(value)
            group_layout.addWidget(caption)
            totals_layout.addLayout(group_layout, 1)
        layout.addWidget(totals)
        groups = QTableWidget(0, 3, panel)
        groups.setObjectName("previewGroups")
        groups.setShowGrid(False)
        groups.verticalHeader().setDefaultSectionSize(26)
        groups.setHorizontalHeaderLabels(["任务组", "请求", "回图"])
        groups.horizontalHeader().setFixedHeight(24)
        groups.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        groups.verticalHeader().hide()
        groups.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2):
            groups.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        for row, group in enumerate(preview.get("groups", ())):
            groups.insertRow(row)
            name = group.get("name") or GROUP_KINDS.get(group.get("kind"), group.get("id", ""))
            reference = group.get("reference_path")
            if reference:
                name = f"{name} · {Path(reference).name}"
            values = (name, group["request_count"], group["expected_images"])
            for col, value in enumerate(values):
                entry = QTableWidgetItem(str(value))
                if col == 0 and reference:
                    entry.setToolTip(f"共用参考图：{reference}")
                groups.setItem(row, col, entry)
        groups.setFixedHeight(24 + 26 * min(groups.rowCount(), 5))
        groups.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        groups.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        layout.addWidget(groups)
        if hidden:
            note = QLabel(f"{hidden} 项因筛选隐藏，仍纳入本次发送。\n"
                          "如不发送这些任务，返回检查后清除筛选并取消勾选。")
            note.setObjectName("previewHidden")
            note.setWordWrap(True)
            layout.addWidget(note)
        names = {group["id"]: group.get("name", group["id"]) for group in preview.get("groups", ())}
        warning = []
        if preview["unknown"]:
            missing = list(dict.fromkeys(names[row["group_id"]] for row in preview["unknown"]
                          if isinstance(row, dict) and row.get("group_id") in names))
            warning.append("能力未验证" + (" · " + "、".join(missing) if missing else "")
                           + "\n网关未声明这些能力，实际支持情况以网关响应为准。")
        if preview["conflicts"]:
            warning.append("所选任务组存在已知不兼容，不能发送。")
        if warning:
            label = QLabel("\n".join(warning))
            label.setObjectName("previewUnknown")
            label.setWordWrap(True)
            layout.addWidget(label)
        route_note = "\n实际出图使用的模型可在 Codex++ 请求日志中核对。" if self.catalog.source == "codex_plus_plus" else ""
        details = QPlainTextEdit(f"网关：{preview['endpoint']}\n请求模型：{model}\n"
                                 f"并发：{preview['initial_concurrency']} 起步，上限 {preview['max_concurrency']}"
                                 f"{route_note}\n\n{self.check_lines(preview)}")
        details.setReadOnly(True)
        details.setMaximumHeight(145)
        details.hide()
        expand = QPushButton("查看参数明细")
        expand.setObjectName("submitTextButton")
        expand.setCheckable(True)
        expand.toggled.connect(details.setVisible)
        layout.addWidget(expand, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(details)
        layout.addStretch(1)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        back, send = QPushButton("返回检查"), QPushButton("确认发送")
        send.setObjectName("submitConfirm")
        send.setStyleSheet(CONFIRM_BUTTON_STYLE)
        send.setEnabled(not preview["conflicts"])
        buttons.addWidget(back)
        buttons.addWidget(send)
        layout.addLayout(buttons)
        decision = QEventLoop(panel)
        accepted = False

        def confirm():
            nonlocal accepted
            accepted = True
            decision.quit()

        panel.dismissed.connect(decision.quit)
        back.clicked.connect(decision.quit)
        close.clicked.connect(decision.quit)
        send.clicked.connect(confirm)
        self.compact_back.clicked.connect(decision.quit)
        self.compact_confirm.clicked.connect(confirm)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), panel).activated.connect(decision.quit)
        self.compact_confirm.setEnabled(not preview["conflicts"])

        def place_actions(orientation):
            compact = orientation == Qt.Orientation.Vertical
            self.compact_back.setVisible(compact)
            self.compact_confirm.setVisible(compact)
            back.setVisible(not compact)
            send.setVisible(not compact)

        self.splitter.orientationChanged.connect(place_actions)
        self.confirming = True
        self.send_preview = panel
        self.controls.hide()
        self.preview_filter_summary.show()
        self.filter_note.hide()
        self.check_note.hide()
        self.side.addWidget(panel)
        self.side.setCurrentWidget(panel)
        self.set_preview_row_density(True)
        self.tasks.setColumnHidden(OUTPUTS, True)
        self.tasks.setColumnHidden(DETAIL, False)
        self.tasks.fit_columns()
        self.update_buttons()
        self.send.hide()
        place_actions(self.splitter.orientation())
        (self.compact_back if self.splitter.orientation() == Qt.Orientation.Vertical else back).setFocus()
        try:
            decision.exec()
        finally:
            self.confirming = False
            self.send_preview = None
            self.controls.show()
            self.preview_filter_summary.hide()
            self.filter_note.show()
            self.check_note.show()
            self.splitter.orientationChanged.disconnect(place_actions)
            self.compact_back.clicked.disconnect(decision.quit)
            self.compact_confirm.clicked.disconnect(confirm)
            self.compact_back.hide()
            self.compact_confirm.hide()
            self.send.show()
            self.side.setCurrentWidget(self.review_side)
            self.side.removeWidget(panel)
            panel.deleteLater()
            self.tasks.setColumnHidden(DETAIL, True)
            self.tasks.setColumnHidden(OUTPUTS, False)
            self.set_preview_row_density(False)
            self.tasks.fit_columns()
            self.update_buttons()
        return accepted

    def set_preview_row_density(self, preview):
        header = self.tasks.verticalHeader()
        header.setDefaultSectionSize(38 if preview else 46)
        if self.expanded_task is not None:
            self.tasks.setRowHeight(self.rows[self.expanded_task] + 1, 62 if preview else 80)

    def pause_current(self):
        if self.stop:
            self.stop.set()
            self.status.setText("正在停止自动重跑，等待在途请求收尾…" if self.automating
                                else "正在暂停，等待已发送请求收尾…")
            self.update_buttons()

    def choose_resume_concurrency(self):
        scheduler = (self.last or {}).get("scheduler", {})
        current = scheduler.get("concurrency", 1)
        cap = scheduler.get("limit", MAX_CONCURRENCY)
        dialog = QMessageBox(self.page)
        dialog.setWindowTitle("继续此运行")
        dialog.setText(f"当前保护并发为 {current}，可在本轮上限 {cap} 内指定恢复并发。")
        dialog.setInformativeText("限流冷却未结束时，会等冷却结束再继续。")
        keep = dialog.addButton("沿用保护值", QMessageBox.ButtonRole.AcceptRole)
        specify = dialog.addButton("指定恢复并发", QMessageBox.ButtonRole.ActionRole)
        cancel = dialog.addButton(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(keep)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        if dialog.clickedButton() == keep:
            return True, None
        if dialog.clickedButton() == specify:
            value, ok = QInputDialog.getInt(self.page, "指定恢复并发", "并发数（仍受网关上限约束）", cap, 1, cap)
            return ok, value if ok else None
        return False, None

    def resume_current(self):
        batch, run_id = self.batch.currentData()[0], self.run.currentData()
        try:
            gateway = self.gateway_config()
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        confirmed, concurrency = self.choose_resume_concurrency()
        if not confirmed:
            return
        self.busy_job(lambda stop: resume_run(batch, run_id, gateway, stop_event=stop, on_event=self.events.put,
                                              resume_concurrency=concurrency, retry_inbox=self.retry_inbox),
                      self.run_finished, pausable=True)

    def run_finished(self, result):
        selected = self.batch.currentData()
        run_id = result.get("run_id")
        finished = run_id and (result.get("scheduler") or {}).get("state") == "finished"
        if not selected:
            return
        batch = selected[0]
        deferred = list(self.deferred_retries.pop(run_id, {}))
        limit = self.max_rounds.value()

        def load(_):
            from batch_image.timing import read_run_timing

            choices = list_batch_choices(self.window.workspace) if run_id else None
            feedback = ""
            if deferred:
                try:
                    queue_run_retry(batch, run_id, deferred, max_retries=limit)
                    feedback = f"已加入当前队列 {len(deferred)} 项，继续此运行时发送。"
                except (OSError, ValueError) as exc:
                    feedback = str(exc)
            history = self.read_history(batch)
            try:
                record = read_run_timing(batch / "runs" / run_id) if finished else None
            except (OSError, ValueError, KeyError):
                record = None
            try:
                latest_status = run_status(batch, run_id) if run_id else result
            except (OSError, ValueError, KeyError):
                latest_status = result
            return choices, (*history[:2], latest_status), record, feedback

        def apply(value):
            choices, history, record, feedback = value
            if choices is not None:
                self.refresh_batch_choices(preserve_missing=True, choices=choices)
            self.refresh_runs(run_id, loaded=history)
            self.show_status(history[2])
            if feedback:
                self.review_note.setText(feedback)
            if record:
                average, total = record.get("avg_image_seconds"), record.get("elapsed_seconds")
                parts = [f"单张平均 {average:.2f} 秒" if average is not None else "单张平均未记录",
                         f"运行总历时 {total:.2f} 秒" if total is not None else ""]
                self.status.setText(self.status.text() + "\n" + " · ".join(filter(None, parts)))

        if self.window.smoke:
            apply(load(None))
        else:
            self.start_load("正在更新批次与运行结果…", load, apply)

    def show_row(self, item):
        task_id, state = item.get("id"), item.get("state")
        row = self.rows.get(task_id)
        if row is None:
            return
        self.task_states[task_id] = state
        status = QTableWidgetItem(STATE.get(state, ""))
        self.tasks.setItem(row, STATUS, status)
        reason_code = item.get("reason")
        reason = REASONS.get(reason_code, reason_code)
        if item.get("reason") == "parameter_rejected" or (
                item.get("http_status") == 400 and item.get("error_code") == "tokenhub_image_background_unsupported"):
            reason = "当前路由不接受透明背景参数 · 改用网关默认 · 更换模型"
        if item.get("reason") == "rate_limited" and item.get("rate_limit_explicit"):
            reason = "网关明确报告限流（429）"
        elapsed = item.get("elapsed_seconds")
        notes = [str(value) for value in (reason, f"用时：{elapsed:.1f} 秒" if isinstance(elapsed, (int, float))
                                          else None) if value]
        if item.get("provider_request_id"):
            notes.append(f"网关请求编号：{item['provider_request_id']}")
        if error := item.get("message") or item.get("error"):
            notes.append(str(error))
        if notes:
            self.task_details[task_id] = "\n".join(notes)
            status.setToolTip("点击状态展开任务详情")
        else:
            self.task_details.pop(task_id, None)
        self.tasks.setItem(row, DETAIL, QTableWidgetItem("收起" if self.expanded_task == task_id
                                                         else "展开" if notes else ""))
        if self.expanded_task == task_id and self.inline_detail:
            self.inline_detail.setPlainText(self.task_details.get(task_id, ""))

    def show_task_detail(self, row, column):
        if column not in (STATUS, DETAIL):
            return
        task = self.tasks.item(row, TASK)
        if task is None:
            return
        task_id = task.data(Qt.ItemDataRole.UserRole)
        was_expanded = task_id == self.expanded_task
        self.close_task_detail()
        if was_expanded or task_id not in self.task_details:
            return
        row = self.rows[task_id]
        self.expanded_task = task_id
        self.tasks.item(row, DETAIL).setText("收起")
        self.shift_rows(row, 1)
        self.tasks.insertRow(row + 1)
        self.tasks.setSpan(row + 1, 0, 1, self.tasks.columnCount())
        self.inline_detail = QPlainTextEdit(self.task_details[task_id], self.tasks)
        self.inline_detail.setReadOnly(True)
        self.inline_detail.setAccessibleName("任务详细原因")
        self.tasks.setCellWidget(row + 1, 0, self.inline_detail)
        self.tasks.setRowHeight(row + 1, 62 if self.confirming else 80)

    def shift_rows(self, after, change):
        for task_id, index in self.rows.items():
            if index > after:
                self.rows[task_id] = index + change

    def close_task_detail(self):
        if self.expanded_task is None:
            return
        row = self.rows[self.expanded_task]
        if cell := self.tasks.item(row, DETAIL):
            cell.setText("展开" if self.expanded_task in self.task_details else "")
        self.expanded_task = self.inline_detail = None
        self.tasks.removeRow(row + 1)
        self.shift_rows(row, -1)

    def show_status(self, status):
        self.last = status
        for item in status.get("requests", []):
            self.show_row(item)
        if "requests" in status:
            self.apply_filters()
            if run_id := status.get("run_id") or self.run.currentData():
                source = self.shown_batch, run_id
                rows = [row for item in status["requests"] if (row := self.review_row_from_status(item))]
                self.set_review_rows(rows, source=source)
                if rows:
                    self.review_note.setText("已按失败原因分类。可检测本地回图后再处理。")
        counts = status.get("counts", {})
        count_text = '　'.join(f'{STATE[key]} {counts.get(key, 0)}'
                              for key in ('pending', 'retry_pending', 'sending', 'done', 'failed', 'uncertain')
                              if key != 'retry_pending' or counts.get(key))
        scheduler = status.get("scheduler", {})
        cap = status.get("next_concurrency") or scheduler.get("concurrency")
        state = STATE.get(scheduler.get("state"), "")
        deadline = scheduler.get("not_before", 0)
        remaining = max(0, math.ceil(deadline - time.time())) if deadline else status.get("resume_after_seconds")
        reasons = REASONS.get(scheduler.get("reason"), "")
        text = '　'.join(value for value in (state, count_text, f'并发 {cap}' if cap else '',
                                              f'冷却 {remaining} 秒' if remaining else '', reasons) if value)
        self.status.setText(text)

    def drain_events(self):
        if not self.thumbnail_updates.empty():
            self.apply_thumbnails()
        if not self.events.empty():
            updating = True
        else:
            updating = False
        updates, feedback = {}, ""
        for _ in range(200):
            try:
                event = self.events.get_nowait()
            except Empty:
                break
            if "counts" in event:
                self.show_status(event)
            if self.busy and self.stop is not None and not self.automating and event.get("run_id"):
                self.active_run_id = event["run_id"]
            if event.get("type") in {"retry_queued", "retry_rejected"}:
                feedback = event.get("message") or "任务已加入当前队列。"
            if isinstance(event.get("state"), dict):
                item = event["state"]
                self.show_row(item)
                if self.active_run_id and self.active_run_id == event.get("run_id"):
                    updates[item["id"]] = self.review_row_from_status(item)
                if self.status_filter.currentData() is not None:
                    self.apply_filters()
        if self.active_run_id and (updates or feedback):
            source = self.shown_batch, self.active_run_id
            rows = dict(self.review_items) if self.review_source == source else {}
            for task_id, row in updates.items():
                if row is None:
                    rows.pop(task_id, None)
                else:
                    rows[task_id] = row
            self.set_review_rows(rows.values(), source=source)
            if feedback or rows:
                self.review_note.setText(feedback or "已按失败原因分类。")
        last = getattr(self, "last", None)
        if not updating and last and last.get("scheduler", {}).get("state") == "cooldown":
            # 计时刷新只更新显示，所有派发继续由调度器控制。
            self.show_status({key: value for key, value in last.items() if key != "requests"})


def build_submit(window, page):
    page.submit = SubmitController(window, page)

