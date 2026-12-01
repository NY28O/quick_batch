"""桌面工作台：选择图库、编辑预设和冻结候选。"""

from datetime import datetime
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPlainTextEdit, QPushButton, QScrollArea, QSpinBox, QSplitter, QVBoxLayout, QWidget,
)

from batch_image.catalog_workspace import (
    discover_source_images, filter_source_images, list_presets, make_thumbnail, save_preset,
)
from batch_image.workbench import compose_preset_prompt, create_candidate_snapshot


_PAGE_SIZE = 48
_USER = Qt.ItemDataRole.UserRole
_CHECKED = Qt.CheckState.Checked
_UNCHECKED = Qt.CheckState.Unchecked


class PreparePanel(QWidget):
    batch_frozen = Signal(object)

    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.window = window
        self.source_dir = None
        self.catalog = []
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
        self._extra_params = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        directory = QHBoxLayout()
        self.open_library = QPushButton("选择原图库")
        self.open_library.clicked.connect(self._choose_library)
        self.source_text = QLabel("尚未选择原图库")
        self.source_text.setTextFormat(Qt.TextFormat.PlainText)
        self.source_text.setWordWrap(True)
        self.source_text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        directory.addWidget(self.open_library)
        directory.addWidget(self.source_text, 1)
        layout.addLayout(directory)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 4, 0)
        filters = QHBoxLayout()
        self.filename_filter = QLineEdit()
        self.filename_filter.setPlaceholderText("搜索文件名")
        self.group_filter = QComboBox()
        self.group_filter.addItem("全部组", None)
        self.filename_filter.textChanged.connect(self._filter)
        self.group_filter.currentIndexChanged.connect(self._filter)
        filters.addWidget(self.filename_filter, 1)
        filters.addWidget(self.group_filter)
        left_layout.addLayout(filters)

        self.images = QListWidget()
        self.images.setIconSize(QSize(60, 60))
        self.images.itemChanged.connect(self._check_changed)
        self.images.currentItemChanged.connect(self._show_override)
        left_layout.addWidget(self.images, 1)
        paging = QHBoxLayout()
        self.previous = QPushButton("上一页")
        self.next = QPushButton("下一页")
        self.page_text = QLabel()
        self.previous.clicked.connect(lambda: self._show_page(self.page_index - 1))
        self.next.clicked.connect(lambda: self._show_page(self.page_index + 1))
        paging.addWidget(self.previous)
        paging.addWidget(self.page_text, 1)
        paging.addWidget(self.next)
        left_layout.addLayout(paging)
        rows = QHBoxLayout()
        self.pick_filtered = QPushButton("全选筛选结果")
        self.clear = QPushButton("清空已选")
        self.count = QLabel()
        self.pick_filtered.clicked.connect(self._check_filtered)
        self.clear.clicked.connect(self._clear)
        rows.addWidget(self.pick_filtered)
        rows.addWidget(self.clear)
        rows.addWidget(self.count, 1)
        left_layout.addLayout(rows)
        splitter.addWidget(left)

        settings = QScrollArea()
        settings.setWidgetResizable(True)
        settings.setMinimumWidth(270)
        splitter.addWidget(settings)
        controls = QWidget()
        settings.setWidget(controls)
        form = QFormLayout(controls)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.presets = QComboBox()
        self.presets.addItem("选择一个预设…", None)
        self.presets.currentIndexChanged.connect(self._apply_preset)
        form.addRow("命名预设", self.presets)
        preset_actions = QHBoxLayout()
        self.save = QPushButton("保存修改")
        self.save_as = QPushButton("另存为")
        self.save.clicked.connect(lambda: self._save_preset(replace=True))
        self.save_as.clicked.connect(lambda: self._save_preset(replace=False))
        preset_actions.addWidget(self.save)
        preset_actions.addWidget(self.save_as)
        form.addRow(preset_actions)

        self.prompt = QPlainTextEdit()
        self.prompt.setPlaceholderText("填写用于本批次的提示词")
        self.prompt.setMinimumHeight(75)
        self.prompt.setMaximumHeight(120)
        self.prompt.textChanged.connect(self._prompt_changed)
        form.addRow("批量提示词", self.prompt)
        self.image_prompt = QPlainTextEdit()
        self.image_prompt.setPlaceholderText("可选，追加到每张图的默认提示词")
        self.image_prompt.setMinimumHeight(62)
        self.image_prompt.setMaximumHeight(86)
        self.image_prompt.textChanged.connect(self._prompt_changed)
        form.addRow("逐图模板", self.image_prompt)
        self.size = self._parameter(("auto", "1024x1024", "1536x1024", "1024x1536"))
        self.quality = self._parameter(("auto", "low", "medium", "high"))
        self.format = self._parameter(("png", "jpeg", "webp"))
        self.amount = QSpinBox()
        self.amount.setRange(1, 10)
        form.addRow("输出尺寸", self.size)
        form.addRow("输出质量", self.quality)
        form.addRow("输出格式", self.format)
        form.addRow("每图输出数", self.amount)

        self.override = QPlainTextEdit()
        self.override.setPlaceholderText("留空时使用批量提示词和逐图模板")
        self.override.setMinimumHeight(66)
        self.override.setMaximumHeight(100)
        self.override.textChanged.connect(self._set_override)
        self.detail = QLabel("选择列表中的一张图片")
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setWordWrap(True)
        form.addRow(self.detail)
        form.addRow("逐图提示词", self.override)
        self.final_prompt = QPlainTextEdit()
        self.final_prompt.setReadOnly(True)
        self.final_prompt.setMinimumHeight(66)
        self.final_prompt.setMaximumHeight(100)
        form.addRow("最终提示词", self.final_prompt)

        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)

        actions = QHBoxLayout()
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.freeze = QPushButton("冻结候选")
        self.freeze.clicked.connect(self._freeze)
        actions.addWidget(self.status, 1)
        actions.addWidget(self.freeze)
        layout.addLayout(actions)
        self._show_page(0)
        self._show_override(None)

    @staticmethod
    def _parameter(options):
        field = QComboBox()
        field.setEditable(True)
        field.addItem("网关默认", "")
        field.addItems(options)
        return field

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
        self.status.setText("正在读取原图库…")
        self.window.run_job(lambda stop: discover_source_images(source),
                            lambda catalog: self._set_library(source, catalog), self._failed)

    def _set_library(self, source, catalog):
        self.source_dir, self.catalog = source, catalog
        self.checked.clear()
        self.overrides.clear()
        self.source_text.setText(str(source))
        self.group_filter.blockSignals(True)
        self.group_filter.clear()
        self.group_filter.addItem("全部组", None)
        for group in sorted({row.group for row in catalog if row.group is not None}):
            self.group_filter.addItem(f"第 {group} 组", group)
        if any(row.group is None for row in catalog):
            self.group_filter.addItem("无组号", "ungrouped")
        self.group_filter.blockSignals(False)
        self.filename_filter.blockSignals(True)
        self.filename_filter.clear()
        self.filename_filter.blockSignals(False)
        self._filter()
        self._set_busy(False)
        self.status.setText(f"找到 {len(catalog)} 张图片" if catalog else "此目录顶层没有 PNG、JPEG 或 WebP 图片")

    def _set_busy(self, busy):
        self._busy = busy
        self.open_library.setEnabled(not busy)
        self._update_actions()

    def _failed(self, message):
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
        self.freeze.setEnabled(bool(self.checked) and not self._busy
                               and (bool(self._default_prompt().strip()) or self.checked.issubset(self.overrides)))
        self.save.setEnabled(self._active_preset is not None and prompt_ready and not self._preset_busy)
        self.save_as.setEnabled(prompt_ready and not self._preset_busy)

    def _load_presets(self, rows, active=None):
        self.presets.blockSignals(True)
        self.presets.clear()
        self.presets.addItem("选择一个预设…", None)
        for row in rows:
            self.presets.addItem(row["name"], row)
            if row["name"] == active:
                self.presets.setCurrentIndex(self.presets.count() - 1)
        self.presets.blockSignals(False)
        self._active_preset = self.presets.currentData()
        self._update_actions()

    def _apply_preset(self, *_):
        preset = self.presets.currentData()
        self._active_preset = preset
        if preset is not None:
            self.prompt.setPlainText(preset["prompt"])
            self.image_prompt.setPlainText(preset.get("image_prompt", ""))
            params = dict(preset["params"])
            for key, field in (("size", self.size), ("quality", self.quality), ("output_format", self.format)):
                value = params.pop(key, None)
                field.setEditText(str(value)) if value is not None else field.setCurrentIndex(0)
            amount = params.pop("n", 1)
            self.amount.setValue(amount if type(amount) is int else 1)
            self._extra_params = params
        self._update_actions()

    def _preset_value(self, name=None):
        params = dict(self._extra_params)
        for key, field in (("size", self.size), ("quality", self.quality), ("output_format", self.format)):
            value = field.currentText().strip()
            if value and value != "网关默认":
                params[key] = value
        params["n"] = self.amount.value()
        result = {"prompt": self.prompt.toPlainText(), "params": params}
        if self.image_prompt.toPlainText().strip():
            result["image_prompt"] = self.image_prompt.toPlainText()
        if name is not None:
            result["name"] = name
        return result

    def _save_preset(self, *, replace):
        if replace:
            if self._active_preset is None:
                return
            name = self._active_preset["name"]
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

        def failed(message):
            self._preset_busy = False
            self._update_actions()
            self.status.setText(message)

        self.window.run_job(worker, done, failed)

    def _freeze(self):
        if not self.freeze.isEnabled() or self.source_dir is None:
            return
        source = self.source_dir
        active = self._active_preset
        preset = self._preset_value(active["name"] if active else None)
        selected = []
        for row in self.catalog:
            if row.task_id not in self.checked:
                continue
            task = {"id": row.task_id, "path": row.filename}
            if row.task_id in self.overrides:
                task["prompt"] = self.overrides[row.task_id]
            selected.append(task)
        name = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
        batch_dir = (self.window.workspace / "batches" / name).absolute()
        self._set_busy(True)
        self.status.setText(f"正在核对并冻结 {len(selected)} 张候选图片…")

        def worker(stop):
            if stop.is_set():
                raise ValueError("已取消冻结")
            create_candidate_snapshot(source, selected, preset, batch_dir)
            return batch_dir

        def done(path):
            self._set_busy(False)
            self.status.setText(f"已冻结 {len(selected)} 张候选图片：{path.name}")
            self.batch_frozen.emit(path)

        self.window.run_job(worker, done, self._failed)


def build_prepare(window, page) -> PreparePanel:
    panel = PreparePanel(window, page)
    page.content.addWidget(panel)
    return panel
