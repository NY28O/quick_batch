"""桌面工作台：选择图库、编辑预设和冻结候选。"""

from datetime import datetime
from functools import lru_cache
from itertools import islice
from pathlib import Path
from threading import Lock
from uuid import uuid4

from PySide6.QtCore import QAbstractListModel, QModelIndex, QSize, Qt, QTimer, Signal
from PIL import Image
from PySide6.QtGui import QColor, QIcon, QImageReader, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget,
    QListView, QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSpinBox,
    QSizePolicy, QSplitter, QSplitterHandle, QStackedWidget, QVBoxLayout, QWidget,
)

from batch_image.catalog_workspace import (
    discover_source_images, filter_source_images, list_presets, make_thumbnail, save_preset,
)
from batch_image.workbench import GROUP_LABELS, _checked, compose_preset_prompt, create_candidate_snapshot


_PAGE_SIZE = 48
_USER = Qt.ItemDataRole.UserRole
_CHECKED = Qt.CheckState.Checked
_UNCHECKED = Qt.CheckState.Unchecked

_PAGE_STYLE = """
QWidget#prepareSurface, QDialog#prepareDialog { background: #111216; }
QFrame#prepareCard, QFrame#preparePreset { background: #171a21; border: 1px solid #2b2e38; border-radius: 8px; }
QFrame#prepareCard[expanded="true"] { border-color: #49436c; }
QFrame#prepareCard QWidget, QFrame#preparePreset QLabel { background: transparent; }
QFrame#prepareGroupHead[expanded="true"] { background: #212036; border-radius: 7px; }
QFrame#prepareGroupHead:hover { background: #222337; border-radius: 7px; }
QFrame#prepareGroupHead:focus { border: 1px solid #7268ad; border-radius: 7px; }
QFrame#prepareGroupHead QLabel, QFrame#prepareGroupHead QCheckBox { background: transparent; }
QLabel#prepareGroupTitle { font-size: 14px; font-weight: 700; color: #f0eff8; }
QLabel#prepareSection { font-size: 16px; font-weight: 700; color: #f1f1f5; }
QLabel#prepareBadge, QLabel#prepareGroupNumber { background: #2a2646; color: #d2c8ff;
    border: 1px solid #48416d; border-radius: 5px; padding: 2px 6px; }
QLabel#prepareGroupNumber { background: #232530; font-size: 11px; font-weight: 600; }
QLabel#prepareSummary { color: #dfe3f2; }
QFrame#prepareLine, QFrame#prepareLineVertical, QFrame#prepareCard QFrame#prepareLine {
    background: #2b2e38; border: 0; }
QPushButton#prepareAddGroup { background: #28243d; border-color: #524873; }
QPushButton#prepareAddGroup:hover { background: #33294f; }
QFrame#prepareCard QPushButton, QPushButton#prepareSmallButton { min-height: 0; padding: 5px 10px; }
QFrame#prepareCard QPushButton { background: #22252e; }
QFrame#prepareCard QPushButton:hover { background: #2d3040; }
QFrame#prepareCard QPushButton#prepareChevron, QFrame#prepareCard QPushButton#prepareMore,
QFrame#prepareCard QPushButton#prepareTask {
    color: #b5b1d4; background: transparent; border: 0; padding: 3px 0; text-align: left; }
QFrame#prepareCard QPushButton#prepareTask { color: #ececf5; }
QFrame#prepareCard QPushButton#prepareChevron:hover, QFrame#prepareCard QPushButton#prepareMore:hover,
QFrame#prepareCard QPushButton#prepareTask:hover { color: #f2edff; }
QFrame#preparePreset QPlainTextEdit, QFrame#preparePreset QComboBox, QFrame#preparePresetChoice {
    background: #14161d; border: 1px solid #373b48; border-radius: 5px; }
QFrame#preparePresetChoice QLineEdit, QFrame#preparePresetChoice QPushButton {
    background: transparent; border: 0; padding: 4px 7px; }
QFrame#preparePresetChoice QPushButton:hover { color: #d3c5ff; background: #25243a; }
QFrame#preparePreset QComboBox { min-height: 20px; padding: 5px 8px; }
QFrame#preparePreset QPlainTextEdit { padding: 4px 6px; }
"""


class _PresetName(QLineEdit):
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(30)
        self.setPlaceholderText("选择一个预设")

    def focusInEvent(self, event):
        self.setPlaceholderText("")
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.setPlaceholderText("选择一个预设")


class _PrepareHandle(QSplitterHandle):
    def paintEvent(self, event):
        painter = QPainter(self)
        x, y = self.width() // 2, self.height() // 2
        painter.setPen(QColor("#2b2e38"))
        painter.drawLine(x, 0, x, self.height())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QColor("#7772a6") if self.underMouse() else QColor("#41405d"))
        painter.setBrush(QColor("#2b293d"))
        painter.drawRoundedRect(x - 5, y - 15, 10, 30, 4, 4)
        painter.setPen(QPen(QColor("#a2a3c0"), 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for offset in (-8, -4, 0, 4, 8):
            painter.drawPoint(x, y + offset)


class _PrepareSplitter(QSplitter):
    def createHandle(self):
        return _PrepareHandle(self.orientation(), self)


class _GroupHead(QFrame):
    activated = Signal()

    def __init__(self):
        super().__init__()
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pressed = False

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            clicked = self._pressed and self.rect().contains(event.position().toPoint())
            self._pressed = False
            if clicked:
                self.activated.emit()
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter) and not event.isAutoRepeat():
            self.activated.emit()
            event.accept()
        else:
            super().keyPressEvent(event)


class _ChoiceModel(QAbstractListModel):
    def __init__(self, parent, placeholder):
        super().__init__(parent)
        self.placeholder = placeholder
        self.choices = ()

    def set_choices(self, choices):
        self.beginResetModel()
        self.choices = choices
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.choices) + 1

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        row = index.row()
        if not index.isValid() or row < 0 or row > len(self.choices):
            return None
        label, value = self.choices[row - 1] if row else (self.placeholder, None)
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return label
        if role == _USER:
            return value
        return None


def _setup_choice(combo, label):
    model = _ChoiceModel(combo, label)
    combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    combo.setMinimumContentsLength(10)
    view = QListView(combo)
    view.setUniformItemSizes(True)
    view.setLayoutMode(QListView.LayoutMode.Batched)
    combo.setView(view)
    combo.setModel(model)
    return model


class _GeneratedModel(QAbstractListModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.group = None
        self.count = 0

    def set_group(self, group):
        self.beginResetModel()
        self.group = group
        self.count = group["count"] if group else 0
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else self.count

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if self.group is None or role != Qt.ItemDataRole.DisplayRole or not index.isValid():
            return None
        row = index.row()
        title = GROUP_LABELS[self.group["kind"]]
        suffix = "  ·  单项覆盖" if row in self.group["generated"] else ""
        return f"{title} · {row + 1:03d}{suffix}"


class _GeneratedList(QListView):
    def setCurrentRow(self, row):
        model = self.model()
        self.setCurrentIndex(model.index(row, 0) if 0 <= row < model.rowCount() else QModelIndex())

    def currentRow(self):
        return self.currentIndex().row()


@lru_cache(maxsize=64)
def _verified_reference_image(path, file_stat):
    try:
        with Image.open(path, formats=("PNG", "JPEG", "WEBP")) as opened:
            opened.verify()
        return True
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False


def _reference_is_valid(path):
    if path is None or ".." in path.parts or path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        return False
    try:
        path = _checked(path)
        if not path.is_file():
            return False
        info = path.stat()
        key = (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
        return 0 < info.st_size <= 50 * 1024 ** 2 and _verified_reference_image(path, key)
    except (OSError, ValueError):
        return False


class _ReferenceDropZone(QFrame):
    pathChanged = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.path = None
        self.setAcceptDrops(True)
        self.setObjectName("prepareReference")
        self.setStyleSheet("QFrame#prepareReference { border: 1px dashed #5d587b; border-radius: 6px; }")
        layout = QHBoxLayout(self)
        self.preview = QLabel()
        self.preview.setFixedSize(72, 54)
        self.message = QLabel("拖入参考图，或选择文件")
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        self.message.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.choose = QPushButton("选择文件")
        self.clear_button = QPushButton("清除")
        self.clear_button.setEnabled(False)
        self.choose.clicked.connect(self._choose)
        self.clear_button.clicked.connect(self.clear)
        layout.addWidget(self.preview)
        layout.addWidget(self.message, 1)
        layout.addWidget(self.choose)
        layout.addWidget(self.clear_button)

    def _set_path(self, path):
        path = Path(path).absolute()
        try:
            if not _reference_is_valid(path):
                raise ValueError("无效参考图")
            reader = QImageReader(str(path))
            reader.setAutoTransform(True)
            reader.setScaledSize(reader.size().scaled(self.preview.size(), Qt.AspectRatioMode.KeepAspectRatio))
            pix = QPixmap.fromImage(reader.read())
            if pix.isNull():
                raise ValueError("无效参考图")
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            self.message.setText("无法读取参考图")
            return False
        self.path = path
        self.preview.setPixmap(pix)
        self.message.setText(f"已选择：{path.name}")
        self.message.setToolTip(str(path))
        self.clear_button.setEnabled(True)
        self.pathChanged.emit(path)
        return True

    def set_path(self, path):
        return self._set_path(path)

    def clear(self):
        self.path = None
        self.preview.clear()
        self.message.setText("拖入参考图，或选择文件")
        self.message.setToolTip("")
        self.clear_button.setEnabled(False)
        self.pathChanged.emit(None)

    def _choose(self):
        result, _ = QFileDialog.getOpenFileName(self, "选择共用参考图", "", "图片 (*.png *.jpg *.jpeg *.webp)")
        if result:
            self._set_path(result)

    def dragEnterEvent(self, event):
        if any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        for url in urls:
            if url.isLocalFile() and self._set_path(url.toLocalFile()):
                if len(urls) > 1:
                    self.message.setText(f"已选第一张可用图片：{self.path.name}")
                event.acceptProposedAction()
                return
        event.ignore()


class PreparePanel(QWidget):
    batch_frozen = Signal(object)

    def __init__(self, window, parent=None, *, heading_actions=None):
        super().__init__(parent)
        self.setStyleSheet(_PAGE_STYLE)
        self.window = window
        self.source_dir = None
        self.catalog = []
        self._rows_by_id = {}
        self._scan_lock = Lock()
        self._scan_progress = None
        self._scan_timer = QTimer(self)
        self._scan_timer.setInterval(50)
        self._scan_timer.timeout.connect(self._show_scan_progress)
        self.filtered = []
        self.checked = set()
        self.overrides = {}
        self.page_index = 0
        self._thumb_stop = None
        self._thumb_request = 0
        self._busy = False
        self._presets_loaded = False
        self._preset_busy = False
        self._active_preset = None
        self._preset_baseline = ("", "", "")
        self._new_named = False
        self._preset_switching = False
        self._extra_params = {}
        self.groups = []
        self._group = None
        self._group_busy = False
        self._generated_index = None
        self._library_generation = 0
        self._managing_groups = False
        self._selected_group_ids = set()
        self._shared_status = ""
        self._frozen_draft = None


        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        self.open_library = QPushButton("选择原图库…")
        self.open_library.clicked.connect(self._choose_library)
        self.source_text = QLabel("尚未选择原图库", self)
        self.source_text.hide()
        self.open_library.setToolTip(self.source_text.text())
        if heading_actions is not None:
            heading_actions.addWidget(self.open_library)
        else:
            layout.addWidget(self.open_library, 0, Qt.AlignmentFlag.AlignRight)

        self.cards = []
        self._expanded_group = None
        self._card_thumbs = {}
        self._card_pending = set()
        self._setting_width = False
        self._splitter_sized = False
        self._saved_settings_width = None
        self.splitter = _PrepareSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setObjectName("prepareSplitter")
        self.splitter.setHandleWidth(32)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(12)
        group_header = QHBoxLayout()
        label = QLabel("任务分组")
        label.setObjectName("prepareSection")
        group_header.addWidget(label)
        self.group_stat = QLabel()
        self.group_stat.setObjectName("muted")
        group_header.addWidget(self.group_stat)
        group_header.addStretch(1)
        self.add_group = QPushButton("＋ 添加任务组")
        self.add_group.setObjectName("prepareAddGroup")
        self.add_group.setMinimumHeight(34)
        menu = QMenu(self.add_group)
        for kind, title in GROUP_LABELS.items():
            menu.addAction(title, lambda kind=kind: self._add_group_and_edit(kind))
        self.add_group.setMenu(menu)
        group_header.addWidget(self.add_group)
        self.presets_drawer = QPushButton("预设…")
        self.presets_drawer.clicked.connect(self._open_presets_drawer)
        group_header.addWidget(self.presets_drawer)
        self.presets_drawer.hide()
        self.manage_groups = QPushButton("管理任务组")
        self.manage_groups.clicked.connect(self._toggle_group_management)
        group_header.addWidget(self.manage_groups)
        self.delete_groups = QPushButton("删除选中")
        self.delete_groups.clicked.connect(self._delete_selected_groups)
        self.delete_groups.hide()
        group_header.addWidget(self.delete_groups)
        group_header.setContentsMargins(0, 6, 0, 0)
        left_layout.addLayout(group_header)
        left_layout.addWidget(self._line())

        self.group_list = QListWidget(self)
        self.group_list.hide()
        self.group_list.currentRowChanged.connect(self._select_group)

        group_scroll = self._scroll_area()
        group_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        card_host = QWidget()
        card_host.setObjectName("prepareSurface")
        self.card_layout = QVBoxLayout(card_host)
        self.card_layout.setContentsMargins(0, 0, 0, 0)
        self.card_layout.setSpacing(9)
        self.card_layout.addStretch(1)
        group_scroll.setWidget(card_host)
        left_layout.addWidget(group_scroll, 1)
        self.splitter.addWidget(left)

        self.group_editor = QDialog(self)
        self.group_editor.setObjectName("prepareDialog")
        self.group_editor.resize(760, 610)
        editor_layout = QVBoxLayout(self.group_editor)
        output_form = QFormLayout()
        self.images_per_task = QSpinBox()
        self.images_per_task.setRange(1, 10)
        self.images_per_task.setAccessibleName("每项回图数")
        self.images_per_task.valueChanged.connect(self._images_per_task_changed)
        output_form.addRow("每项回图数", self.images_per_task)
        editor_layout.addLayout(output_form)
        self.group_stack = QStackedWidget()
        editor_layout.addWidget(self.group_stack, 1)
        edit = QWidget()
        edit_layout = QVBoxLayout(edit)
        edit_layout.setContentsMargins(0, 0, 0, 0)
        self.group_stack.addWidget(edit)
        self.shared_reference = _ReferenceDropZone()
        self.shared_reference.pathChanged.connect(self._shared_reference_changed)
        edit_layout.addWidget(self.shared_reference)
        filters = QHBoxLayout()
        self.filename_filter = QLineEdit()
        self.filename_filter.setPlaceholderText("搜索文件名")
        self.group_filter = QComboBox()
        self._group_choices = _setup_choice(self.group_filter, "全部组")
        self.filename_filter.textChanged.connect(self._filter)
        self.group_filter.currentIndexChanged.connect(self._filter)
        filters.addWidget(self.filename_filter, 1)
        filters.addWidget(self.group_filter)
        edit_layout.addLayout(filters)

        self.images = QListWidget()
        self.images.setIconSize(QSize(60, 60))
        self.images.itemChanged.connect(self._check_changed)
        self.images.currentItemChanged.connect(self._show_override)
        edit_layout.addWidget(self.images, 1)
        paging = QHBoxLayout()
        self.previous = QPushButton("上一页")
        self.next = QPushButton("下一页")
        self.page_text = QLabel()
        self.previous.clicked.connect(lambda: self._show_page(self.page_index - 1))
        self.next.clicked.connect(lambda: self._show_page(self.page_index + 1))
        paging.addWidget(self.previous)
        paging.addWidget(self.page_text, 1)
        paging.addWidget(self.next)
        edit_layout.addLayout(paging)
        rows = QHBoxLayout()
        self.pick_filtered = QPushButton("全选筛选结果")
        self.clear = QPushButton("清空已选")
        self.count = QLabel()
        self.pick_filtered.clicked.connect(self._check_filtered)
        self.clear.clicked.connect(self._clear)
        rows.addWidget(self.pick_filtered)
        rows.addWidget(self.clear)
        rows.addWidget(self.count, 1)
        edit_layout.addLayout(rows)

        self.override = QPlainTextEdit()
        self.override.setPlaceholderText("留空时使用批量提示词和逐图模板")
        self.override.setFixedHeight(67)
        self.override.textChanged.connect(self._set_override)
        self.detail = QLabel("选择列表中的一张图片")
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setWordWrap(True)
        self.final_prompt = QPlainTextEdit()
        self.final_prompt.setReadOnly(True)
        self.final_prompt.setFixedHeight(67)
        self.edit_detail = QWidget()
        detail_form = QFormLayout(self.edit_detail)
        detail_form.setContentsMargins(0, 0, 0, 0)
        detail_form.addRow(self.detail)
        detail_form.addRow("逐图提示词", self.override)
        detail_form.addRow("最终提示词", self.final_prompt)
        edit_layout.addWidget(self.edit_detail)

        generated = QWidget()
        generated_layout = QVBoxLayout(generated)
        generated_layout.setContentsMargins(0, 0, 0, 0)
        generated_form = QFormLayout()
        self.group_count = QSpinBox()
        self.group_count.setRange(1, 10000)
        self.group_count.setValue(1)
        self.group_count.valueChanged.connect(self._generated_count_changed)
        generated_form.addRow("任务数量", self.group_count)
        generated_layout.addLayout(generated_form)
        self.generated_list = _GeneratedList()
        self.generated_list.setUniformItemSizes(True)
        self.generated_list.setLayoutMode(QListView.LayoutMode.Batched)
        self._generated_model = _GeneratedModel(self.generated_list)
        self.generated_list.setModel(self._generated_model)
        self.generated_list.selectionModel().currentChanged.connect(
            lambda current, _: self._generated_selected(current.row()))
        generated_layout.addWidget(self.generated_list, 1)
        self.generated_override = QPlainTextEdit()
        self.generated_override.setPlaceholderText("留空则沿用批次提示词")
        self.generated_override.setFixedHeight(76)
        self.generated_override.textChanged.connect(self._generated_override_changed)
        generated_layout.addWidget(self.generated_override)
        self.group_stack.addWidget(generated)
        editor_actions = QHBoxLayout()
        remove_group = QPushButton("移除组")
        remove_group.clicked.connect(self._remove_group)
        complete = QPushButton("完成")
        complete.setObjectName("primary")
        complete.clicked.connect(self.group_editor.accept)
        editor_actions.addWidget(remove_group)
        editor_actions.addStretch(1)
        editor_actions.addWidget(complete)
        editor_layout.addLayout(editor_actions)

        self.settings = self._scroll_area()
        self.settings.setMinimumWidth(268)
        self.splitter.addWidget(self.settings)
        self.preset_dialog = QDialog(self)
        self.preset_dialog.setObjectName("prepareDialog")
        self.preset_dialog.setWindowTitle("批次预设")
        self.preset_dialog.resize(385, 590)
        self.preset_dialog_layout = QVBoxLayout(self.preset_dialog)

        controls = QWidget()
        controls.setObjectName("prepareSurface")
        self.settings.setWidget(controls)
        presets_layout = QVBoxLayout(controls)
        presets_layout.setContentsMargins(0, 0, 0, 0)
        presets_layout.setSpacing(12)
        named, named_form = self._preset_card(presets_layout)
        self.named_preset_panel = named
        self.new_preset = QPushButton("＋ 新增预设")
        self.new_preset.clicked.connect(self._new_preset)
        self._preset_header(named_form, "命名预设", self.new_preset)

        self.presets = QComboBox(self)
        self.presets.hide()
        self.presets.addItem("选择一个预设…", None)
        self.presets.currentIndexChanged.connect(self._apply_preset)
        self.preset_name = _PresetName()
        self.preset_name.textChanged.connect(self._update_actions)
        chooser = QFrame()
        chooser.setObjectName("preparePresetChoice")
        choice = QHBoxLayout(chooser)
        choice.setContentsMargins(0, 0, 0, 0)
        choice.setSpacing(0)
        choice.addWidget(self.preset_name, 1)
        choose = QPushButton("▾")
        choose.setAccessibleName("选择命名预设")
        choose.setFixedWidth(28)
        choose.setObjectName("preparePresetArrow")
        choose.clicked.connect(lambda: self._show_preset_menu(chooser))
        choice.addWidget(choose)
        self._preset_field(named_form, "预设名称", chooser)

        self.prompt = QPlainTextEdit()
        self.prompt.setPlaceholderText("填写用于本批次的提示词")
        self.prompt.setMinimumHeight(112)
        self.prompt.textChanged.connect(self._prompt_changed)
        self._preset_field(named_form, "批量提示词", self.prompt, stretch=3)
        self.image_prompt = QPlainTextEdit()
        self.image_prompt.setPlaceholderText("可选，追加到每张图的默认提示词")
        self.image_prompt.setMinimumHeight(78)
        self.image_prompt.textChanged.connect(self._prompt_changed)
        self._preset_field(named_form, "逐图模板", self.image_prompt, stretch=2)

        preset_actions = QHBoxLayout()
        self.save = QPushButton("保存修改")
        self.save_as = QPushButton("另存为")
        self.save.clicked.connect(lambda: self._save_preset(replace=self._active_preset is not None))
        self.save_as.clicked.connect(lambda: self._save_preset(replace=False))
        for button in (self.save, self.save_as):
            button.setObjectName("prepareSmallButton")
            preset_actions.addWidget(button)
        preset_actions.addStretch(1)
        named_form.addLayout(preset_actions)
        self._preset_note(named_form, "新增时清空表单；切换前提示处理未保存的修改。")

        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        layout.addWidget(self.splitter, 1)
        layout.addWidget(self._line())

        actions = QHBoxLayout()
        actions.setSpacing(12)
        self.request_stat = QLabel()
        self.image_stat = QLabel()
        for metric in (self.request_stat, self.image_stat):
            actions.addWidget(metric)
        line = QFrame()
        line.setFrameShape(QFrame.Shape.VLine)
        line.setObjectName("prepareLineVertical")
        line.setFixedHeight(18)
        actions.addWidget(line)
        self.footer_note = QLabel("冻结仅保存在本地")
        self.footer_note.setObjectName("muted")
        actions.addWidget(self.footer_note)
        self.status = QLabel()
        self.status.setObjectName("muted")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status.setWordWrap(True)
        status_area = QVBoxLayout()
        status_area.setSpacing(4)
        status_area.addWidget(self.status)
        self.scan_progress = QProgressBar()
        self.scan_progress.setAccessibleName("原图库读取进度")
        self.scan_progress.setTextVisible(False)
        self.scan_progress.setFixedHeight(8)
        self.scan_progress.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.scan_progress.hide()
        status_area.addWidget(self.scan_progress)
        actions.addLayout(status_area, 1)
        self.freeze = QPushButton("冻结候选  →")
        self.freeze.setObjectName("primary")
        self.freeze.setMinimumHeight(34)
        self.freeze.clicked.connect(self._freeze)
        actions.addWidget(self.freeze)
        layout.addLayout(actions)

        self._add_group("edit")
        self._initial_draft = self._draft_state()
        self._show_page(0)
        self._show_override(None)

    @staticmethod
    def _line():
        line = QFrame()
        line.setObjectName("prepareLine")
        line.setFixedHeight(1)
        return line

    @staticmethod
    def _scroll_area():
        area = QScrollArea()
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setWidgetResizable(True)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        area.viewport().setObjectName("prepareSurface")
        return area

    @staticmethod
    def _preset_card(layout):
        card = QFrame()
        card.setObjectName("preparePreset")
        form = QVBoxLayout(card)
        form.setContentsMargins(14, 13, 14, 13)
        form.setSpacing(8)
        layout.addWidget(card)
        return card, form

    @staticmethod
    def _preset_header(form, title, action):
        layout = QHBoxLayout()
        title_label = QLabel(title)
        title_label.setObjectName("prepareSection")
        layout.addWidget(title_label)
        layout.addStretch(1)
        layout.addWidget(action)
        form.addLayout(layout)

    @staticmethod
    def _preset_field(form, title, field, *, stretch=0):
        layout = QVBoxLayout()
        layout.setSpacing(5)
        label = QLabel(title)
        label.setObjectName("muted")
        label.setBuddy(field)
        layout.addWidget(label)
        layout.addWidget(field, stretch)
        form.addLayout(layout, stretch)

    @staticmethod
    def _preset_note(form, text):
        label = QLabel(text)
        label.setObjectName("muted")
        label.setWordWrap(True)
        form.addWidget(label)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        narrow = event.size().width() < 840
        if narrow == self._setting_width:
            if not narrow and not self._splitter_sized:
                self._size_splitter(event.size().width())
            return
        self._setting_width = narrow
        self.presets_drawer.setVisible(narrow)
        if narrow:
            if self._splitter_sized:
                self._saved_settings_width = self.settings.width()
            self.preset_dialog_layout.addWidget(self.settings)
        else:
            self.preset_dialog.hide()
            self.splitter.addWidget(self.settings)
            self.splitter.setStretchFactor(1, 0)
            self.settings.show()
            self._size_splitter(event.size().width())

    def _size_splitter(self, width):
        if width >= 840:
            self._splitter_sized = True
            right = self._saved_settings_width or min(337, max(274, int(width * .282)))
            self.splitter.setSizes([width - right - self.splitter.handleWidth(), right])

    def _open_presets_drawer(self):
        self.settings.show()
        self.preset_dialog.open()

    def _show_preset_menu(self, chooser):
        menu = QMenu(chooser)
        for index in range(1, self.presets.count()):
            pick = menu.addAction(self.presets.itemText(index))
            pick.setCheckable(True)
            pick.setChecked(index == self.presets.currentIndex())
            pick.triggered.connect(lambda checked=False, i=index: self.presets.setCurrentIndex(i))
        if menu.isEmpty():
            menu.addAction("暂无预设").setEnabled(False)
        menu.exec(chooser.mapToGlobal(chooser.rect().bottomLeft()))

    def _make_card(self, group):
        frame = QFrame()
        frame.setObjectName("prepareCard")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        head = _GroupHead()
        head.setObjectName("prepareGroupHead")
        head.setAccessibleName(GROUP_LABELS[group["kind"]])
        head.activated.connect(lambda: self._toggle_card(group))
        head.setFixedHeight(62)
        bar = QHBoxLayout(head)
        bar.setContentsMargins(11, 0, 11, 0)
        bar.setSpacing(10)
        arrow = QPushButton("›")
        arrow.setObjectName("prepareChevron")
        arrow.setFixedWidth(13)
        arrow.setAccessibleName(f"展开或收起{GROUP_LABELS[group['kind']]}")
        arrow.clicked.connect(lambda: self._toggle_card(group))
        bar.addWidget(arrow)
        number = QLabel()
        number.setObjectName("prepareGroupNumber")
        number.setFixedHeight(26)
        bar.addWidget(number)
        titles = QVBoxLayout()
        titles.setSpacing(4)
        titles.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        title = QLabel(GROUP_LABELS[group["kind"]])
        title.setObjectName("prepareGroupTitle")
        titles.addWidget(title)
        description = QLabel()
        description.setTextFormat(Qt.TextFormat.PlainText)
        description.setObjectName("muted")
        description.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        description.setMinimumWidth(216)
        titles.addWidget(description)
        bar.addLayout(titles)
        bar.addStretch(1)
        summary = QLabel()
        summary.setObjectName("prepareSummary")
        bar.addWidget(summary)
        edit = QPushButton("编辑组")
        edit.setMinimumHeight(34)
        edit.clicked.connect(lambda: self._edit_group(group))
        bar.addWidget(edit)
        selected = QCheckBox()
        selected.setAccessibleName(f"选中任务组：{GROUP_LABELS[group['kind']]}")
        selected.setVisible(self._managing_groups)
        selected.toggled.connect(lambda checked, g=group: self._set_group_selected(g["id"], checked))
        bar.insertWidget(0, selected)
        layout.addWidget(head)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(12, 0, 12, 5)
        body_layout.setSpacing(0)
        body.hide()
        layout.addWidget(body)
        self.card_layout.insertWidget(len(self.cards), frame)
        self.cards.append({"frame": frame, "head": head, "arrow": arrow, "number": number, "description": description,
                           "summary": summary, "body": body, "layout": body_layout,
                           "visible": 3, "signature": None, "selected": selected, "edit": edit})

    def _toggle_card(self, group):
        if self._managing_groups:
            self._set_group_selected(group["id"], group["id"] not in self._selected_group_ids)
            return
        if self._expanded_group == group["id"]:
            self._expanded_group = None
            self._update_actions()
        else:
            row = self.groups.index(group)
            if self.group_list.currentRow() == row:
                self._select_group(row)
            else:
                self.group_list.setCurrentRow(row)

    def _edit_group(self, group, task_id=None):
        row = self.groups.index(group)
        if self.group_list.currentRow() != row:
            self.group_list.setCurrentRow(row)
        if task_id is not None and group["kind"] in ("edit", "shared"):
            if task_id not in [entry.task_id for entry in self.filtered]:
                self.group_filter.setCurrentIndex(0)
                self.filename_filter.clear()
            match = next((i for i, entry in enumerate(self.filtered) if entry.task_id == task_id), None)
            if match is not None:
                self._show_page(match // _PAGE_SIZE)
                self.images.setCurrentRow(match % _PAGE_SIZE)
        elif isinstance(task_id, int):
            self.generated_list.setCurrentRow(task_id)
        self.group_editor.setWindowTitle(f"编辑组 · {GROUP_LABELS[group['kind']]}")
        self.group_editor.open()

    def _card_image(self, label, task_id):
        if icon := self._card_thumbs.get(task_id):
            label.setPixmap(icon.pixmap(QSize(42, 31)))
        else:
            label.clear()

    def _load_card_images(self, ids):
        ids = ids.difference(self._card_thumbs, self._card_pending)
        if not ids or self.source_dir is None:
            return
        source = self.source_dir
        ids = ids.intersection(self._rows_by_id)
        rows = [self._rows_by_id[task_id] for task_id in ids]
        self._card_pending.update(ids)

        def worker(stop):
            result = {}
            for row in rows:
                if stop.is_set():
                    break
                try:
                    result[row.task_id] = make_thumbnail(source, row, edge=84)
                except (OSError, ValueError, SyntaxError):
                    result[row.task_id] = None
            return result

        generation = self._library_generation

        def done(result):
            if generation != self._library_generation:
                return
            self._card_pending.difference_update(ids)
            for task_id, data in result.items():
                pix = QPixmap()
                self._card_thumbs[task_id] = QIcon(pix) if data and pix.loadFromData(data, "PNG") else None
            self._update_cards()

        job = self.window.run_job(worker, done, lambda _: done(dict.fromkeys(ids)))
        if job is None:
            self._card_pending.difference_update(ids)

    def _card_row(self, task, group, per_task):
        row = QWidget()
        row.setFixedHeight(42)
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(9)
        task_id, name, image_id, overridden = task
        if group["kind"] in ("edit", "shared"):
            selected = QCheckBox()
            selected.setObjectName("prepareTaskCheck")
            selected.setAccessibleName(f"保留任务：{name}")
            selected.setChecked(True)
            selected.toggled.connect(lambda checked: self._set_card_check(group, task_id, checked))
            line.addWidget(selected)
        else:
            line.addSpacing(19)
        if image_id is not None:
            pic = QLabel()
            pic.setFixedSize(42, 31)
            self._card_image(pic, image_id)
            line.addWidget(pic)
        name_button = QPushButton(name.replace("&", "&&"))
        name_button.setToolTip(name)
        name_button.setObjectName("prepareTask")
        name_button.setMinimumWidth(0)
        name_button.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        name_button.clicked.connect(lambda: self._edit_group(group, task_id))
        line.addWidget(name_button, 1)
        state = QLabel("单项覆盖" if overridden else "沿用组提示词")
        state.setObjectName("prepareBadge" if overridden else "muted")
        line.addSpacing(6)
        cell = QWidget()
        cell.setFixedWidth(130)
        cell_layout = QHBoxLayout(cell)
        cell_layout.setContentsMargins(0, 0, 0, 0)
        cell_layout.addWidget(state, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        line.addWidget(cell)
        result = QLabel(f"{per_task}  张")
        result.setFixedWidth(94)
        line.addWidget(result)
        return row

    def _set_card_check(self, group, task_id, checked):
        if checked:
            group["checks"].add(task_id)
        else:
            group["checks"].discard(task_id)
        if group is self._group:
            self._refresh_checks()
        else:
            self._update_actions()

    def _more_tasks(self, group, card, count):
        if card["visible"] >= count:
            card["visible"] = 3
        else:
            card["visible"] = min(count, card["visible"] + 24)
        self._update_cards()

    def _update_cards(self):
        requests = expected = 0
        thumb_ids = set()
        descriptions = {"edit": "每项使用各自的参考图", "text": "无需参考图，可覆盖单项提示词"}
        for index, (group, card) in enumerate(zip(self.groups, self.cards)):
            kind = group["kind"]
            per_task = self._group_image_count(group)
            count = self._task_count(group)
            requests += count
            expected += count * per_task
            shared = group["reference_path"]
            card["number"].setText(f"{index + 1:02d}")
            card["description"].setText(descriptions.get(kind, f"每项共用「{shared.name}」" if shared
                                                         else "尚未选择共用参考图"))
            card["description"].setToolTip(card["description"].text())
            prefix = "选中 " if kind == "shared" else ""
            card["summary"].setText(f"<b>{prefix}{count} 项</b> · 每项 {per_task} 张")
            card["arrow"].setVisible(not self._managing_groups)
            card["edit"].setVisible(not self._managing_groups)
            card["selected"].setVisible(self._managing_groups)
            blocked = card["selected"].blockSignals(True)
            card["selected"].setChecked(group["id"] in self._selected_group_ids)
            card["selected"].blockSignals(blocked)
            expanded = not self._managing_groups and self._expanded_group == group["id"]
            if card["frame"].property("expanded") != expanded:
                for widget in (card["frame"], card["head"]):
                    widget.setProperty("expanded", expanded)
                    widget.style().unpolish(widget)
                    widget.style().polish(widget)
                card["arrow"].setText("▾" if expanded else "›")
            card["body"].setVisible(expanded)
            if not expanded:
                continue
            if kind in ("edit", "shared"):
                body_rows = [(row.task_id, Path(row.filename).stem, row.task_id, row.task_id in group["overrides"])
                             for row in islice((row for row in self.catalog if row.task_id in group["checks"]),
                                               card["visible"])]
            else:
                body_rows = [(i, f"{GROUP_LABELS[kind]} · {i + 1:03d}", None, i in group["generated"])
                             for i in range(min(count, card["visible"]))]
            thumb_ids.update(row[2] for row in body_rows if row[2] is not None)
            signature = (tuple(body_rows), count, per_task, tuple(
                (i, self._card_thumbs[i].cacheKey() if self._card_thumbs.get(i) else 0) for _, _, i, _ in body_rows))
            if card["signature"] == signature:
                continue
            card["signature"] = signature
            contents = card["layout"]
            while contents.count():
                item = contents.takeAt(0)
                widget = item.widget()
                widget.hide()
                widget.deleteLater()
            if not body_rows:
                hint = QLabel("编辑组以选择图片或修改单项提示词。")
                hint.setObjectName("muted")
                hint.setMinimumHeight(38)
                contents.addWidget(hint)
                continue
            header = QWidget()
            header.setFixedHeight(32)
            labels = QHBoxLayout(header)
            labels.setContentsMargins(40, 0, 0, 0)
            labels.setSpacing(9)
            for title, width in (("原图 / 任务名", None), ("单项提示词", 130), ("预计回图", 94)):
                label = QLabel(title)
                label.setObjectName("muted")
                if width:
                    label.setFixedWidth(width)
                labels.addWidget(label, 0 if width else 1)
            contents.addWidget(header)
            for task in body_rows:
                contents.addWidget(self._line())
                contents.addWidget(self._card_row(task, group, per_task))
            contents.addWidget(self._line())
            if count > 3:
                more = QWidget()
                more.setFixedHeight(32)
                more_bar = QHBoxLayout(more)
                more_bar.setContentsMargins(40, 0, 0, 0)
                next_button = QPushButton(
                    f"查看其余 {count - len(body_rows)} 项  ▾" if count > len(body_rows) else "收起部分任务  ▴")
                next_button.setObjectName("prepareMore")
                next_button.setFixedHeight(32)
                next_button.clicked.connect(lambda g=group, c=card, n=count: self._more_tasks(g, c, n))
                more_bar.addWidget(next_button)
                more_bar.addStretch(1)
                contents.addWidget(more)
        self.group_stat.setText(f"已选 {len(self._selected_group_ids)} / {len(self.groups)} 组"
                                if self._managing_groups else f"{len(self.groups)} 组任务")
        self.delete_groups.setEnabled(bool(self._selected_group_ids))
        self.request_stat.setText(f"<b>{requests}</b>  请求")
        self.image_stat.setText(f"<b>{expected}</b>  预计回图")
        self._load_card_images(thumb_ids)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._presets_loaded:
            self._presets_loaded = True
            workspace = self.window.workspace
            self.window.run_job(lambda stop: list_presets(workspace), self._load_presets,
                                lambda message: self.status.setText("读取预设失败：" + message))

    def _choose_library(self):
        result = QFileDialog.getExistingDirectory(
            self, "选择原图库", str(self.source_dir) if self.source_dir else "",
        )
        if not result:
            return
        source = Path(result)
        self._set_busy(True)
        self.status.setText("正在统计原图库中的图片…")
        self.scan_progress.setRange(0, 0)
        self.scan_progress.show()
        with self._scan_lock:
            self._scan_progress = None
        self._scan_timer.start()
        job = self.window.run_job(
            lambda stop: discover_source_images(source, on_progress=self._record_scan_progress, stop_event=stop),
            lambda catalog: self._set_library(source, catalog), self._failed,
        )
        if job is None:
            self._finish_scan_progress()
            self._set_busy(False)

    def _record_scan_progress(self, processed, total):
        with self._scan_lock:
            self._scan_progress = processed, total

    def _show_scan_progress(self):
        with self._scan_lock:
            progress = self._scan_progress
        if progress is not None:
            processed, total = progress
            self.scan_progress.setRange(0, max(1, total))
            self.scan_progress.setValue(processed)
            self.status.setText(f"正在读取原图库 · 已处理 {processed} / {total} 张")

    def _finish_scan_progress(self):
        self._scan_timer.stop()
        self.scan_progress.hide()

    def _set_library(self, source, catalog):
        self._finish_scan_progress()
        self._library_generation += 1
        self._card_thumbs.clear()
        self._card_pending.clear()
        self.source_dir, self.catalog = source, catalog
        self._rows_by_id = {row.task_id: row for row in catalog}
        for group in self.groups:
            group["checks"].clear()
            group["overrides"].clear()
            if not _reference_is_valid(group["reference_path"]):
                group["reference_path"] = None
        self.source_text.setText(str(source))
        self.open_library.setToolTip(str(source))
        self.group_filter.blockSignals(True)
        choices = [(f"第 {group} 组", group) for group in sorted({row.group for row in catalog if row.group is not None})]
        if any(row.group is None for row in catalog):
            choices.append(("无组号", "ungrouped"))
        self._group_choices.set_choices(choices)
        self.group_filter.setCurrentIndex(0)
        self.group_filter.blockSignals(False)
        self.filename_filter.blockSignals(True)
        self.filename_filter.clear()
        self.filename_filter.blockSignals(False)
        self.filtered = catalog
        self.page_index = 0
        self._select_group(self.group_list.currentRow(), keep_expansion=True)
        self._set_busy(False)
        self.status.setText(f"找到 {len(catalog)} 张图片" if catalog else "此目录顶层没有 PNG、JPEG 或 WebP 图片")
        self._update_actions()

    def _add_group(self, kind):
        group = {"id": uuid4().hex[:12], "kind": kind, "checks": set(), "overrides": {},
                 "generated": {}, "count": 1, "image_count": None, "reference_path": None}
        self.groups.append(group)
        self.group_list.addItem(GROUP_LABELS[kind])
        self._make_card(group)
        self.group_list.setCurrentRow(len(self.groups) - 1)
        return group

    def _add_group_and_edit(self, kind):
        self._edit_group(self._add_group(kind))

    def _remove_group(self):
        row = self.group_list.currentRow()
        if row < 0:
            return
        group = self.groups[row]
        if (group["checks"] or group["kind"] != "edit") and QMessageBox.question(
                self, "移除任务组", "移除此任务组及其草稿？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        self._delete_groups({group["id"]})

    def _toggle_group_management(self):
        self._managing_groups = not self._managing_groups
        self.manage_groups.setText("退出管理" if self._managing_groups else "管理任务组")
        self.delete_groups.setVisible(self._managing_groups)
        self.add_group.setVisible(not self._managing_groups)
        self._selected_group_ids.clear()
        self._update_actions()

    def _set_group_selected(self, group_id, selected):
        if not self._managing_groups or not any(g["id"] == group_id for g in self.groups):
            return
        if selected:
            self._selected_group_ids.add(group_id)
        else:
            self._selected_group_ids.discard(group_id)
        self._update_actions()

    def _delete_selected_groups(self):
        selected = self._selected_group_ids.copy()
        if not selected:
            return
        if QMessageBox.question(self, "删除任务组", f"删除选中的 {len(selected)} 个草稿任务组？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        self._delete_groups(selected)

    def _delete_groups(self, ids):
        old_row, active = self.group_list.currentRow(), self._group
        self.group_list.blockSignals(True)
        for index in range(len(self.groups) - 1, -1, -1):
            if self.groups[index]["id"] not in ids:
                continue
            self.groups.pop(index)
            self.group_list.takeItem(index)
            frame = self.cards.pop(index)["frame"]
            self.card_layout.removeWidget(frame)
            frame.hide()
            frame.deleteLater()
        self._selected_group_ids.difference_update(ids)
        if active in self.groups:
            row = self.groups.index(active)
        else:
            row = min(old_row, len(self.groups) - 1)
        keep_expansion = self._expanded_group not in ids
        self.group_list.setCurrentRow(row)
        self.group_list.blockSignals(False)
        self._select_group(row, keep_expansion=keep_expansion)
        if not self.groups:
            self.group_editor.accept()

    def has_unfrozen_draft(self):
        return self._draft_state() != (self._frozen_draft or self._initial_draft)

    def _draft_state(self):
        groups = tuple((group["id"], group["kind"], frozenset(group["checks"]), group["overrides"].copy(),
                        group["generated"].copy(), group["count"], group["image_count"], group["reference_path"])
                       for group in self.groups)
        return self._preset_form(), self._extra_params.copy(), groups

    def _select_group(self, row, *, keep_expansion=False):
        self._group_busy = True
        try:
            self._group = group = self.groups[row] if 0 <= row < len(self.groups) else None
            if not keep_expansion:
                self._expanded_group = group["id"] if group else None
            self.group_stack.setEnabled(group is not None)
            self._refresh_images_per_task()
            edit = group is None or group["kind"] in ("edit", "shared")
            shared = group is not None and group["kind"] == "shared"
            self.group_stack.setCurrentIndex(0 if edit else 1)
            self.edit_detail.setVisible(edit)
            self.shared_reference.setVisible(shared)
            self.shared_reference.blockSignals(True)
            try:
                self.shared_reference.clear()
                if shared and group["reference_path"]:
                    if not self.shared_reference.set_path(group["reference_path"]):
                        group["reference_path"] = None
            finally:
                self.shared_reference.blockSignals(False)
            if edit:
                self.checked = group["checks"] if group else set()
                self.overrides = group["overrides"] if group else {}
                self._show_page(self.page_index)
            else:
                self.checked = set()
                self.overrides = {}
                self.group_count.setValue(group["count"])
                self._refresh_generated()
        finally:
            self._group_busy = False
        self._update_actions()

    def _refresh_generated(self):
        group = self._group
        self._generated_index = None
        row = max(0, self.generated_list.currentRow())
        selection = self.generated_list.selectionModel()
        selection.blockSignals(True)
        self._generated_model.set_group(group)
        self.generated_list.setCurrentRow(min(row, group["count"] - 1))
        selection.blockSignals(False)
        self._generated_selected(self.generated_list.currentRow())

    def _shared_reference_changed(self, path):
        if self._group and self._group["kind"] == "shared" and not self._group_busy:
            self._group["reference_path"] = path
            self._update_actions()

    @staticmethod
    def _task_count(group):
        return group["count"] if group["kind"] == "text" else len(group["checks"])

    def _generated_count_changed(self, count):
        if self._group and self._group["kind"] == "text" and not self._group_busy:
            self._group["count"] = count
            self._refresh_generated()
            self._update_actions()

    def _group_image_count(self, group):
        if group["image_count"] is not None:
            return group["image_count"]
        value = self._extra_params.get("n", self._extra_params.get("num_images", 1))
        return value if group["kind"] != "text" and type(value) is int and 1 <= value <= 10 else 1

    def _refresh_images_per_task(self):
        self.images_per_task.setEnabled(self._group is not None)
        blocked = self.images_per_task.blockSignals(True)
        self.images_per_task.setValue(self._group_image_count(self._group) if self._group else 1)
        self.images_per_task.blockSignals(blocked)

    def _images_per_task_changed(self, value):
        if self._group is not None:
            self._group["image_count"] = value
            self._update_actions()

    def _generated_selected(self, row):
        self._generated_index = row
        self.generated_override.blockSignals(True)
        self.generated_override.setPlainText(self._group["generated"].get(row, ""))
        self.generated_override.blockSignals(False)

    def _generated_override_changed(self):
        row = self._generated_index
        if self._group is None or self._group["kind"] != "text" or row is None or row < 0:
            return
        value = self.generated_override.toPlainText().strip()
        overrides = self._group["generated"]
        if value:
            overrides[row] = value
        else:
            overrides.pop(row, None)
        changed = self._generated_model.index(row, 0)
        if changed.isValid():
            self._generated_model.dataChanged.emit(changed, changed, [Qt.ItemDataRole.DisplayRole])
        self._update_actions()

    def _set_busy(self, busy):
        self._busy = busy
        self.open_library.setEnabled(not busy)
        self._update_actions()

    def _failed(self, message):
        self._finish_scan_progress()
        self._set_busy(False)
        self.status.setText(message)

    def _filter(self, *_):
        group = self.group_filter.currentData()
        catalog = self.catalog
        if group == "ungrouped":
            catalog = [row for row in catalog if row.group is None]
            group = None
        self.filtered = filter_source_images(catalog, self.filename_filter.text(), group)
        self._show_page(0)

    def _show_page(self, index):
        pages = max(1, (len(self.filtered) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        self.page_index = max(0, min(index, pages - 1))
        offset = self.page_index * _PAGE_SIZE
        rows = self.filtered[offset:offset + _PAGE_SIZE]
        current = self._current_id()
        self.images.blockSignals(True)
        self.images.clear()
        for row in rows:
            item = QListWidgetItem(row.filename)
            item.setData(_USER, row.task_id)
            item.setToolTip(row.filename)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(_CHECKED if row.task_id in self.checked else _UNCHECKED)
            self.images.addItem(item)
            if row.task_id == current:
                self.images.setCurrentItem(item)
        self.images.blockSignals(False)
        self._show_override(self.images.currentItem())
        self.page_text.setText(f"{self.page_index + 1} / {pages} 页")
        self.previous.setEnabled(self.page_index > 0)
        self.next.setEnabled(self.page_index + 1 < pages)
        self._update_actions()
        self._load_thumbnails(rows)

    def _load_thumbnails(self, rows):
        if self._thumb_stop is not None:
            self._thumb_stop.set()
        self._thumb_request += 1
        number, source = self._thumb_request, self.source_dir
        if not rows or source is None:
            return

        def worker(stop):
            previews = {}
            for row in rows:
                if stop.is_set():
                    break
                try:
                    previews[row.task_id] = make_thumbnail(source, row)
                except (OSError, ValueError, SyntaxError):
                    previews[row.task_id] = None
            return previews

        self._thumb_stop = self.window.run_job(
            worker, lambda previews: self._show_thumbnails(number, previews),
            lambda message: self.status.setText("读取缩略图失败：" + message) if number == self._thumb_request else None,
        )

    def _show_thumbnails(self, number, previews):
        if number != self._thumb_request:
            return
        self.images.blockSignals(True)
        for index in range(self.images.count()):
            item = self.images.item(index)
            data = previews.get(item.data(_USER))
            pixmap = QPixmap()
            if data and pixmap.loadFromData(data, "PNG"):
                item.setIcon(QIcon(pixmap))
            elif item.data(_USER) in previews:
                item.setToolTip(item.text() + " · 无法读取缩略图")
        self.images.blockSignals(False)

    def _check_changed(self, item):
        task_id = item.data(_USER)
        if item.checkState() == _CHECKED:
            self.checked.add(task_id)
        else:
            self.checked.discard(task_id)
        self._update_actions()

    def _check_filtered(self):
        self.checked.update(row.task_id for row in self.filtered)
        self._refresh_checks()

    def _clear(self):
        self.checked.clear()
        self._refresh_checks()

    def _refresh_checks(self):
        self.images.blockSignals(True)
        for index in range(self.images.count()):
            item = self.images.item(index)
            item.setCheckState(_CHECKED if item.data(_USER) in self.checked else _UNCHECKED)
        self.images.blockSignals(False)
        self._update_actions()

    def _current_id(self):
        item = self.images.currentItem()
        return item.data(_USER) if item else None

    def _default_prompt(self):
        return compose_preset_prompt(self.prompt.toPlainText(), self.image_prompt.toPlainText())

    def _show_default_in_editor(self):
        task_id = self._current_id()
        inherited = self._default_prompt() if self.image_prompt.toPlainText().strip() else ""
        self.override.blockSignals(True)
        self.override.setPlainText(self.overrides.get(task_id, inherited) if task_id is not None else "")
        self.override.blockSignals(False)

    def _show_override(self, item, *_):
        self.detail.setText(item.text() if item else "选择列表中的一张图片")
        self.override.setEnabled(item is not None)
        self._show_default_in_editor()
        self._update_prompt_preview()

    def _set_override(self):
        task_id = self._current_id()
        if task_id is not None:
            value = self.override.toPlainText()
            if value.strip():
                self.overrides[task_id] = value
            else:
                self.overrides.pop(task_id, None)
        self._update_prompt_preview()

    def _prompt_changed(self):
        if self._current_id() not in self.overrides:
            self._show_default_in_editor()
        self._update_prompt_preview()

    def _update_prompt_preview(self):
        task_id = self._current_id()
        if task_id is not None:
            self.final_prompt.setPlainText(self.overrides.get(task_id, self._default_prompt()))
        else:
            self.final_prompt.clear()
        self._update_actions()

    def _update_actions(self):
        if not hasattr(self, "freeze"):
            return
        prompt_ready = bool(self.prompt.toPlainText().strip())
        self.count.setText(f"已选 {len(self.checked)}")
        self.pick_filtered.setEnabled(bool(self.filtered) and not self._busy)
        self.clear.setEnabled(bool(self.checked) and not self._busy)
        total = 0
        valid = True
        default = bool(self._default_prompt().strip())
        shared_status = ""
        for index, group in enumerate(self.groups):
            kind = group["kind"]
            count = self._task_count(group)
            total += count
            if kind in ("edit", "shared"):
                valid &= default or group["checks"].issubset(group["overrides"])
                if kind == "shared":
                    issue = "请勾选原图" if not count else ""
                    if not _reference_is_valid(group["reference_path"]):
                        issue = "请选择有效的共用参考图" if count else "请勾选原图并选择有效的共用参考图"
                    if issue:
                        valid = False
                        if not shared_status:
                            shared_status = f"任务组 {index + 1:02d}：{issue}"
            else:
                valid &= default or all(i in group["generated"] for i in range(count))
            self.group_list.item(index).setText(
                f"{index + 1:02d}  {GROUP_LABELS[kind]}  ·  {count} 项"
                f"  ·  每项 {self._group_image_count(group)} 张")
        self._update_cards()
        self.freeze.setEnabled(total > 0 and valid and not self._busy)
        self.freeze.setToolTip(shared_status)
        if not self._busy:
            if shared_status:
                self.status.setText(shared_status)
            elif self._shared_status and self.status.text() == self._shared_status:
                self.status.clear()
            self._shared_status = shared_status
        self.save.setText("保存预设" if self._new_named else "保存修改")
        self.save.setEnabled((self._active_preset is not None or bool(self.preset_name.text().strip()))
                             and prompt_ready and not self._preset_busy)
        self.save_as.setEnabled(prompt_ready and not self._preset_busy)
        self.new_preset.setEnabled(not self._preset_busy)
        self.presets.setEnabled(not self._preset_busy)

    def _preset_form(self):
        return self.preset_name.text(), self.prompt.toPlainText(), self.image_prompt.toPlainText()

    def _may_switch_preset(self, after_save):
        if self._preset_form() == self._preset_baseline:
            return True
        choices = QMessageBox.StandardButton
        picked = QMessageBox.warning(self, "未保存的预设", "当前名称或提示词已修改。",
                                     choices.Save | choices.Discard | choices.Cancel, choices.Cancel)
        if picked == choices.Save:
            self._save_preset(replace=bool(self._active_preset), after_save=after_save)
        return picked == choices.Discard

    def _display_preset(self, preset, *, new=False):
        self._active_preset = preset
        self._new_named = new
        self._extra_params = dict(preset["params"]) if preset else {}
        self._refresh_images_per_task()
        self.preset_name.setText(preset["name"] if preset else "")
        self.prompt.setPlainText(preset["prompt"] if preset else "")
        self.image_prompt.setPlainText(preset.get("image_prompt", "") if preset else "")
        self._preset_baseline = self._preset_form()
        self._update_actions()

    def _new_preset(self):
        if self._may_switch_preset(self._open_new_preset):
            self._open_new_preset()

    def _set_preset_index(self, name):
        self.presets.blockSignals(True)
        self.presets.setCurrentIndex(max(0, self.presets.findText(name)) if name else 0)
        self.presets.blockSignals(False)

    def _open_new_preset(self):
        self._set_preset_index(None)
        self._display_preset(None, new=True)
        if self._setting_width and not self.preset_dialog.isVisible() and self.isVisible():
            self._open_presets_drawer()
        self.preset_name.setFocus()

    def _load_presets(self, rows, active=None):
        self.presets.blockSignals(True)
        self.presets.clear()
        self.presets.addItem("选择一个预设…", None)
        for row in rows:
            self.presets.addItem(row["name"], row)
            if row["name"] == active:
                self.presets.setCurrentIndex(self.presets.count() - 1)
        self.presets.blockSignals(False)
        if active is not None:
            self._display_preset(self.presets.currentData())
        self._update_actions()

    def _apply_preset(self, *_):
        preset = self.presets.currentData()
        name = preset["name"] if preset else None

        def apply_after_save():
            self._set_preset_index(name)
            self._display_preset(self.presets.currentData())

        if self._may_switch_preset(apply_after_save):
            self._display_preset(preset)
        else:
            self._set_preset_index(self._active_preset["name"] if self._active_preset else None)

    def _preset_value(self, name=None):
        params = dict(self._extra_params)
        result = {"prompt": self.prompt.toPlainText(), "params": params}
        if self.image_prompt.toPlainText().strip():
            result["image_prompt"] = self.image_prompt.toPlainText()
        if name is not None:
            result["name"] = name
        return result

    def _save_preset(self, *, replace, after_save=None):
        if replace:
            if self._active_preset is None:
                return
            name = self.preset_name.text().strip() or self._active_preset["name"]
            replace = name.casefold() == self._active_preset["name"].casefold()
        elif self._new_named and self.preset_name.text().strip():
            name = self.preset_name.text().strip()
        else:
            name, ok = QInputDialog.getText(self, "另存预设", "预设名称")
            if not ok:
                return
        self._preset_busy = True
        self._update_actions()
        workspace, preset = self.window.workspace, self._preset_value(name)

        def worker(stop):
            saved = save_preset(workspace, preset, replace=replace)
            return list_presets(workspace), saved["name"]

        def done(result):
            self._preset_busy = False
            self._load_presets(*result)
            self.status.setText(f"已保存预设：{result[1]}")
            if after_save is not None:
                after_save()

        def failed(message):
            self._preset_busy = False
            self._update_actions()
            self.status.setText(message)

        self.window.run_job(worker, done, failed)

    def _freeze(self):
        self._update_actions()
        if not self.freeze.isEnabled():
            return
        source = self.source_dir
        preset = self._preset_value(self.preset_name.text().strip() or None)
        selected = []
        default = self._default_prompt()
        used = set()
        for group in self.groups:
            kind = group["kind"]
            meta = {"group_kind": kind, "group_id": group["id"], "group_name": GROUP_LABELS[kind],
                    "params": {"n": self._group_image_count(group)}}
            if kind in ("edit", "shared"):
                if kind == "shared":
                    meta["reference_path"] = str(group["reference_path"])
                for number, row in enumerate(self.catalog):
                    if row.task_id not in group["checks"]:
                        continue
                    task_id = row.task_id
                    if task_id.casefold() in used:
                        task_id = f"task-{group['id']}-{number + 1}"
                    used.add(task_id.casefold())
                    selected.append({"id": task_id, "path": row.filename, "name": row.filename,
                                     "prompt": group["overrides"].get(row.task_id, default), **meta})
            else:
                for index in range(group["count"]):
                    task_id = f"task-{group['id']}-{index + 1}"
                    used.add(task_id.casefold())
                    selected.append({"id": task_id, "path": None,
                                     "name": f"{GROUP_LABELS[kind]} · {index + 1:03d}",
                                     "prompt": group["generated"].get(index, default), **meta})
        name = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
        frozen_draft = self._draft_state()
        batch_dir = (self.window.workspace / "batches" / name).absolute()
        self._set_busy(True)
        self.status.setText(f"正在核对并冻结 {len(selected)} 项任务…")

        def worker(stop):
            if stop.is_set():
                raise ValueError("已取消冻结")
            create_candidate_snapshot(source, selected, preset, batch_dir)
            return batch_dir

        def done(path):
            self._frozen_draft = frozen_draft
            self._set_busy(False)
            self.status.setText(f"已冻结 {len(selected)} 项任务：{path.name}")
            self.batch_frozen.emit(path)

        self.window.run_job(worker, done, self._failed)


def build_prepare(window, page) -> PreparePanel:
    panel = PreparePanel(window, page, heading_actions=getattr(page, "heading_actions", None))
    page.content.addWidget(panel)
    page.prepare = panel
    return panel
