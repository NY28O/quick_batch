"""批量提交页面。网络操作由工作台后台线程执行。"""

import math
import os
import time
from datetime import datetime
from queue import Empty, SimpleQueue

from PySide6.QtCore import QTimer, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QFormLayout, QGridLayout, QGroupBox,
                               QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
                               QPushButton, QSpinBox, QTableWidget, QVBoxLayout,
                               QTableWidgetItem, QWidget)

from batch_image.capabilities import (PARAMETER_FIELDS, Gateway, is_local_codex_gateway, load_codex_gateway_config,
                                      parameter_options, supports_operation)
from batch_image.manifest import MAX_CONCURRENCY
from batch_image.parameter_adapter import adapt_parameters, selection_options
from batch_image.submission import execute_run, preview_run, probe_task, resume_run, run_status
from batch_image.workbench import list_workbench_batches, list_workbench_runs


STATE = {"pending": "待发", "sending": "在途", "done": "成功", "failed": "失败", "uncertain": "待核查",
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


class SubmitController:
    def __init__(self, window, page):
        self.window, self.page = window, page
        self.catalog = self.gateway = self.stop = None
        self.busy = False
        self.events = SimpleQueue()
        self.rows = {}
        self._table_locked = False
        self.unchecked = {}
        self.shown_batch = None
        self.status = QLabel("刷新模型列表后选择本次运行配置。")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.batch = QComboBox()
        self.endpoint = QLineEdit(os.environ.get("BATCH_IMAGE_BASE_URL", ""))
        self.endpoint.setPlaceholderText("留空时，「刷新模型」自动连接本机 Codex++")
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
        self.local_check_state = QLabel("本地参数检查：未检查")
        self.pilot_state = QLabel("当前设置试跑：未试跑")
        for label in (self.model_list_state, self.local_check_state, self.pilot_state):
            label.setTextFormat(Qt.TextFormat.PlainText)
        self.limit = QSpinBox()
        self.limit.setRange(1, MAX_CONCURRENCY)
        self.limit.setValue(MAX_CONCURRENCY)
        self.run = QComboBox()
        self.reload = QPushButton("刷新")
        self.fetch = QPushButton("刷新模型")
        self.check = QPushButton("检查当前设置")
        self.probe = QPushButton("试跑所选行")
        self.send = QPushButton("预览并确认发送")
        self.send.setObjectName("primary")
        self.pause = QPushButton("暂停")
        self.resume = QPushButton("继续此运行")
        self.review_uncertain = QPushButton("检测待核查")
        self.retry_uncertain = QPushButton("重跑选中的待核查")
        self.retry_uncertain.setToolTip("在任务列表中用 Ctrl 或 Shift 选中要重跑的待核查行")
        self.timing = QPushButton("用时记录")
        self.all = QPushButton("全选")
        self.none = QPushButton("全不选")
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setVisible(False)
        self.details.setMaximumHeight(130)
        self.tasks = QTableWidget(0, 5)
        self.tasks.setMinimumHeight(150)
        self.tasks.setHorizontalHeaderLabels(["发送", "任务", "原图", "状态", "用时或原因"])
        self.tasks.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.tasks.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tasks.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tasks.setCornerButtonEnabled(False)
        self.tasks.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.tasks.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.tasks.verticalScrollBar().setSingleStep(24)
        self.tasks.horizontalHeader().setStretchLastSection(True)
        self.tasks.itemChanged.connect(self.remember_selection)
        self.tasks.itemSelectionChanged.connect(self.update_buttons)
        controls = QWidget()
        form = QFormLayout(controls)
        form.setContentsMargins(0, 0, 0, 0)
        for title, items in (("冻结批次", [self.batch, self.reload]), ("网关", [self.endpoint, self.fetch]),
                             ("密钥", [self.key]), ("运行设置", [QLabel("并发上限"), self.limit]),
                             ("历史运行", [self.run, self.resume, self.pause])):
            row = QHBoxLayout()
            for item in items:
                row.addWidget(item)
            form.addRow(title, row)
        parameters = QGroupBox("参数设置")
        parameters.setObjectName("parameterSettings")
        params_layout = QGridLayout(parameters)
        params_layout.setContentsMargins(7, 6, 7, 6)
        model_label = QLabel("模型")
        model_label.setBuddy(self.model)
        params_layout.addWidget(model_label, 0, 0)
        params_layout.addWidget(self.model, 0, 1, 1, 3)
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
        actions = QHBoxLayout()
        for button in (self.all, self.none, self.check, self.probe, self.send):
            actions.addWidget(button)
        actions.addStretch(1)
        history_actions = QHBoxLayout()
        history_actions.addWidget(self.status, 1)
        for button in (self.review_uncertain, self.retry_uncertain, self.timing):
            history_actions.addWidget(button)
        page.content.addWidget(controls)
        page.content.addWidget(parameters)
        states = QHBoxLayout()
        states.addWidget(self.model_list_state)
        states.addWidget(self.local_check_state)
        states.addWidget(self.pilot_state)
        page.content.addLayout(states)
        page.content.addLayout(actions)
        page.content.addLayout(history_actions)
        page.content.addWidget(self.tasks, 1)
        page.content.addWidget(self.details)
        self.reload.clicked.connect(self.refresh_batches)
        self.batch.currentIndexChanged.connect(self.select_batch)
        self.run.currentIndexChanged.connect(self.show_run)
        self.fetch.clicked.connect(self.discover)
        self.check.clicked.connect(lambda: self.preview(False))
        self.send.clicked.connect(lambda: self.preview(True))
        self.probe.clicked.connect(self.probe_selected)
        self.pause.clicked.connect(self.pause_current)
        self.resume.clicked.connect(self.resume_current)
        self.review_uncertain.clicked.connect(self.inspect_uncertain)
        self.retry_uncertain.clicked.connect(self.retry_selected_uncertain)
        self.timing.clicked.connect(self.show_timing)
        self.all.clicked.connect(lambda: self.mark_tasks(Qt.CheckState.Checked))
        self.none.clicked.connect(lambda: self.mark_tasks(Qt.CheckState.Unchecked))
        self.endpoint.textChanged.connect(self.gateway_address_changed)
        self.key.textChanged.connect(self.forget_catalog)
        self.model.currentIndexChanged.connect(self.refresh_parameters)
        self.background.toggled.connect(self.change_old_background)
        self.limit.valueChanged.connect(self.invalidate_check)
        for key, combo in self.parameters.items():
            combo.currentIndexChanged.connect(lambda index, field=key: self.change_parameter(field) if index >= 0 else None)
        self.timer = QTimer(page)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self.drain_events)
        self.timer.start()
        page.on_enter = self.refresh_batches
        self.refresh_parameters()

    def refresh_batches(self):
        if self.busy:
            return
        old = self.batch.currentData()
        self.batch.blockSignals(True)
        self.batch.clear()
        try:
            for path, candidate in list_workbench_batches(self.window.workspace):
                self.batch.addItem(path.name, (path, candidate))
            if old:
                for index in range(self.batch.count()):
                    if self.batch.itemData(index)[0] == old[0]:
                        self.batch.setCurrentIndex(index)
                        break
        except (OSError, ValueError) as exc:
            self.status.setText(str(exc))
        finally:
            self.batch.blockSignals(False)
        self.select_batch()

    def select_batch(self):
        self.tasks.setRowCount(0)
        self.rows = {}
        selected = self.batch.currentData()
        previous = self.shown_batch
        self.shown_batch = selected[0] if selected else None
        if selected:
            unchecked = self.unchecked.get(self.shown_batch, set())
            for row, task in enumerate(selected[1]["selected"]):
                self.tasks.insertRow(row)
                marker = QTableWidgetItem()
                marker.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
                marker.setCheckState(Qt.CheckState.Unchecked if task["id"] in unchecked else Qt.CheckState.Checked)
                self.tasks.setItem(row, 0, marker)
                self.tasks.setItem(row, 1, QTableWidgetItem(task["id"]))
                self.tasks.setItem(row, 2, QTableWidgetItem(task["path"]))
                self.rows[task["id"]] = row
        if previous != self.shown_batch:
            jobs = selected[1]["selected"] if selected else []
            self._parameter_selection.clear()
            self._values = dict.fromkeys(PARAMETER_FIELDS)
            self._legacy_fields = {key for key in PARAMETER_FIELDS
                                   if any((job.get("params") or {}).get(key) is not None for job in jobs)}
            self.background.blockSignals(True)
            self.background.setChecked(False)
            self.background.blockSignals(False)
            self.refresh_parameters()
        self.refresh_runs()
        self.update_buttons()

    def refresh_runs(self, run_id=None):
        old = run_id or self.run.currentData()
        self.run.blockSignals(True)
        self.run.clear()
        self.run.addItem("新运行", None)
        selected = self.batch.currentData()
        if selected:
            for run in list_workbench_runs(selected[0]):
                source_id = (run.get("scheduler") or {}).get("source_run_id")
                suffix = f" · 重跑自 {source_id[:8]}" if isinstance(source_id, str) else ""
                self.run.addItem(f'{run["run_id"][:8]} · {run["model"]}{suffix}', run["run_id"])
        self.run.setCurrentIndex(max(0, self.run.findData(old)))
        self.run.blockSignals(False)
        self.show_run()

    def show_run(self):
        if self.busy:
            return
        for row in self.rows.values():
            self.tasks.setItem(row, 3, QTableWidgetItem(""))
            self.tasks.setItem(row, 4, QTableWidgetItem(""))
        selected, run_id = self.batch.currentData(), self.run.currentData()
        self.last = None
        self.details.clear()
        self.details.hide()
        if selected and run_id:
            try:
                self.show_status(run_status(selected[0], run_id))
            except (OSError, ValueError, KeyError) as exc:
                self.status.setText(f"无法读取运行：{exc}")
        self.update_buttons()

    def update_buttons(self):
        enabled = not self.busy
        selected = self.batch.currentData() is not None
        ready = selected and self.catalog is not None and self.model.currentIndex() >= 0
        for widget in (self.batch, self.reload, self.endpoint, self.key, self.model,
                       self.limit, self.run, self.all, self.none):
            widget.setEnabled(enabled)
        has_model = self.catalog is not None and self.model.currentIndex() >= 0
        self.parameter_panel.setEnabled(enabled)
        self.background.setEnabled(enabled and has_model and (not self._background_unavailable
                                                               or self.background.isChecked()))
        for combo in self.parameters.values():
            combo.setEnabled(enabled and has_model and combo.count() > 1)
        if self._table_locked != self.busy:
            self._table_locked = self.busy
            previous = self.tasks.blockSignals(True)
            try:
                flags = Qt.ItemFlag.ItemIsEnabled
                if enabled:
                    flags |= Qt.ItemFlag.ItemIsUserCheckable
                for row in self.rows.values():
                    self.tasks.item(row, 0).setFlags(flags)
            finally:
                self.tasks.blockSignals(previous)
        self.fetch.setEnabled(enabled)
        self.check.setEnabled(enabled and ready)
        for button in (self.probe, self.send):
            button.setEnabled(enabled and ready and self._supports_edit)
        self.pause.setEnabled(self.stop is not None and not self.stop.is_set())
        counts = (getattr(self, "last", None) or {}).get("counts", {})
        historical = selected and self.run.currentData() is not None
        self.resume.setEnabled(enabled and historical
                               and bool(counts.get("pending") or counts.get("blocked") or counts.get("sending")))
        self.review_uncertain.setEnabled(enabled and historical and bool(counts.get("uncertain")))
        self.retry_uncertain.setEnabled(enabled and historical and bool(self.selected_uncertain_ids()))
        self.timing.setEnabled(enabled and selected)

    def mark_tasks(self, state):
        for row in self.rows.values():
            self.tasks.item(row, 0).setCheckState(state)

    def remember_selection(self, item):
        if self.shown_batch is None or item.column() != 0:
            return
        task = self.tasks.item(item.row(), 1)
        if task is None:
            return
        unchecked = self.unchecked.setdefault(self.shown_batch, set())
        if item.checkState() == Qt.CheckState.Checked:
            unchecked.discard(task.text())
        else:
            unchecked.add(task.text())
        self.invalidate_check()

    def invalidate_check(self):
        self.details.clear()
        self.details.setVisible(False)
        self.local_check_state.setText("本地参数检查：未检查")
        self.pilot_state.setText("当前设置试跑：未试跑")
        self.update_buttons()

    def forget_catalog(self):
        self.catalog = self.gateway = None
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
        model = self.model.currentText()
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
                notes.append("能力未验证：" + "、".join(unknown) + "。可先试跑一项。")
            if effective_background == "transparent" and not self._background_unavailable:
                notes.append("透明效果以回图检测为准。")
            text = " ".join(notes) or "下拉选项根据当前模型的能力声明显示。"
        self.capability_note.setText(text)
        self.invalidate_check()

    def gateway_address_changed(self):
        self.clear_codex_key()
        self.forget_catalog()

    def clear_codex_key(self):
        if self.key.isReadOnly():
            self.key.clear()
            self.key.setReadOnly(False)

    def gateway_config(self):
        return Gateway(self.endpoint.text().strip(), self.key.text() or os.environ.get("BATCH_IMAGE_API_KEY", ""))

    def busy_job(self, function, success, *, pausable=False):
        self.busy = True
        def finished(value):
            self.busy, self.stop = False, None
            self.drain_events()
            success(value)
            self.update_buttons()

        def failed(message):
            self.busy, self.stop = False, None
            self.drain_events()
            self.status.setText(message)
            self.update_buttons()

        stop = self.window.run_job(function, finished, failed)
        if stop is None:
            self.busy = False
        self.stop = stop if pausable else None
        self.update_buttons()

    def discover(self):
        last_model = self.model.currentText()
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
            for model in catalog.models:
                self.model.addItem(model)
            if last_model in catalog.models:
                self.model.setCurrentText(last_model)
            self.model.blockSignals(previous)
            self.refresh_parameters()
            self.model_list_state.setText("模型列表已更新")
            if catalog.source == "codex_plus_plus":
                message = (f"已从 Codex++ 读取 {len(catalog.models)} 个生图模型。实际出图使用的模型可在 Codex++ 请求日志核对。"
                           if catalog.models else "Codex++ 当前供应商池没有可选生图模型，请核对「Agent 接入」的配置。")
            else:
                message = f"已读取 {len(catalog.models)} 个模型。" if catalog.models else "网关未返回可选模型，请刷新。"
            self.status.setText(message)

        self.busy_job(lambda stop: gateway.discover(), update)

    def settings(self):
        return self.model.currentText(), self._parameter_selection.get("background", "default")

    def selected_ids(self):
        return [task_id for task_id, row in self.rows.items()
                if self.tasks.item(row, 0).checkState() == Qt.CheckState.Checked]

    def selected_uncertain_ids(self):
        last = getattr(self, "last", None) or {}
        uncertain = {row["id"] for row in last.get("requests", ()) if row.get("state") == "uncertain"}
        return [item.text() for index in self.tasks.selectionModel().selectedRows()
                if (item := self.tasks.item(index.row(), 1)) is not None and item.text() in uncertain]

    def inspect_uncertain(self):
        from batch_image.uncertain_review import review_uncertain

        batch, run_id = self.batch.currentData()[0], self.run.currentData()
        self.status.setText("正在检查待核查任务的本地回图…")

        def done(report):
            self.show_run()
            self.status.setText(f"已检查 {len(report['rows'])} 项 · 确认成功 {report['promoted']} 项 · "
                                f"仍待核查 {report['remaining']} 项")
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
                                                               on_event=self.events.put),
                          self.run_finished, pausable=True)

        self.busy_job(lambda _: preview_uncertain_retry(batch, run_id, ids, gateway), confirm)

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
        for row in preview["checks"]:
            name = PANEL_LABELS.get(row["field"], FIELDS.get(row["field"], row["field"]))
            reason = row.get("reason")
            note = {
                "jpeg_has_no_alpha": " · JPEG 不支持透明通道",
                "no_compatible_transparent_format": " · 模型没有声明兼容的透明格式",
            }.get(reason, f" · {reason}" if reason and not reason.isascii() else "")
            lines.append(f'{row["id"]} · {name} · {states.get(row["state"], row["state"])} · '
                         f'当前 {row.get("value") if row.get("value") is not None else "未指定"} · '
                         f'声明 {row.get("declared") if row.get("declared") is not None else "无"}' + note)
        if preview["probed_ids"]:
            lines.insert(0, '正式提交仍会发送已试跑任务：' + '、'.join(preview["probed_ids"]))
        if actual := self.actual_model_note(preview.get("actual_models", {})):
            lines.insert(0, actual)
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

    @staticmethod
    def actual_model_note(actual_models):
        if not actual_models:
            return ""
        models = "、".join(dict.fromkeys(actual_models.values()))
        return f"上次试跑实际使用的模型（网关回报）：{models}。下次实际路由可能不同。"

    def preview(self, sending):
        selected = self.batch.currentData()
        model, background = self.settings()
        try:
            preview = preview_run(selected[0], self.selected_ids(), self.gateway.endpoint,
                                  self.catalog, model, background, self.limit.value(), require_pilot=True,
                                  **self.parameter_arguments())
        except (OSError, ValueError, TypeError) as exc:
            self.status.setText(str(exc))
            return
        self.details.setPlainText(self.check_lines(preview))
        self.details.setVisible(True)
        self.local_check_state.setText("本地参数检查：通过" if not preview["conflicts"] else "本地参数检查：有冲突")
        if preview.get("probe_required_ids"):
            self.pilot_state.setText("当前设置试跑：待试跑 " + "、".join(preview["probe_required_ids"]))
        else:
            self.pilot_state.setText("当前设置已试跑" if preview.get("probed_ids") else "当前设置试跑：未试跑")
        if preview["conflicts"]:
            self.status.setText("当前设置存在参数冲突。请检查下方明细。")
            return
        if sending and preview.get("probe_required_ids"):
            self.status.setText("当前设置未经试跑，请先试跑所选行后再批量发送。")
            return
        unknown = "\n部分能力网关未声明，详情见检查结果。" if preview["unknown"] else ""
        probe = ("\n已试跑任务会再次发送：" + '、'.join(preview["probed_ids"])) if preview["probed_ids"] else ""
        route = ("\n这是请求的模型名，实际出图使用的模型以 Codex++ 请求日志为准。"
                 if self.catalog.source == "codex_plus_plus" else "")
        if actual := self.actual_model_note(preview.get("actual_models", {})):
            route += "\n" + actual
        self.status.setText("能力检查完成。" + unknown.strip())
        if not sending:
            return
        answer = QMessageBox.question(self.page, "确认发送", f"原图将发送至 {preview['endpoint']}\n"
                                      f"请求模型：{model}\n"
                                      f"{self.effective_summary(preview)}\n"
                                      f"任务：{preview['task_count']}　预计图片：{preview['expected_images']}\n"
                                      f"并发：{preview['initial_concurrency']} 起步，上限 {preview['max_concurrency']}"
                                      + route + unknown + probe,
                                      QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                      QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes:
            gateway = self.gateway
            self.status.setText("正在复核配置，准备提交…")
            self.busy_job(lambda stop: execute_run(selected[0], preview, gateway, stop_event=stop,
                                                 on_event=self.events.put), self.run_finished, pausable=True)

    def probe_selected(self):
        selection = self.tasks.selectionModel().selectedRows()
        if len(selection) != 1:
            self.status.setText("请在列表中选中一行进行试跑。")
            return
        task_id = self.tasks.item(selection[0].row(), 1).text()
        selected = self.batch.currentData()[0]
        gateway, catalog = self.gateway, self.catalog
        model, background = self.settings()
        params = self.parameter_arguments()
        try:
            preview = preview_run(selected, [task_id], gateway.endpoint, catalog, model, background, 1, **params)
        except (OSError, ValueError, TypeError) as exc:
            self.status.setText(str(exc))
            return
        if preview["conflicts"]:
            self.details.setPlainText(self.check_lines(preview))
            self.details.show()
            self.status.setText("试跑参数与当前网关冲突。请检查下方明细。")
            return
        answer = QMessageBox.question(self.page, "确认单项试跑",
                                      f"发送任务 {task_id} 的原图至 {gateway.endpoint}？\n"
                                      f"请求模型：{model}\n{self.effective_summary(preview)}",
                                      QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                      QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.status.setText(f"正在试跑 {task_id}…")

        def result(record):
            outcome = {"transparent": "回图含真实透明像素", "opaque": "回图没有透明像素",
                       "mixed": "只有部分回图含透明像素", "unknown": "结果待核查"}[record["outcome"]]
            if task_id in self.selected_ids():
                self.preview(False)
            actual = self.actual_model_note({task_id: record["actual_model"]}) if record.get("actual_model") else ""
            self.status.setText(f"试跑 {task_id}：{outcome}。" + ("\n" + actual if actual else ""))

        self.busy_job(lambda stop: probe_task(selected, task_id, gateway, catalog, model, background,
                                             **params), result)

    def pause_current(self):
        if self.stop:
            self.stop.set()
            self.status.setText("正在暂停，等待已发送请求收尾…")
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
                                             resume_concurrency=concurrency),
                      self.run_finished, pausable=True)

    def run_finished(self, result):
        self.refresh_runs(result.get("run_id"))
        self.show_status(result)
        if result.get("run_id") and (result.get("scheduler") or {}).get("state") == "finished":
            from batch_image.timing import read_run_timing

            batch = self.batch.currentData()[0]
            try:
                record = read_run_timing(batch / "runs" / result["run_id"])
            except (OSError, ValueError, KeyError):
                return
            if record:
                average, total = record.get("avg_image_seconds"), record.get("elapsed_seconds")
                parts = [f"单张平均 {average:.2f} 秒" if average is not None else "单张平均未记录",
                         f"运行总历时 {total:.2f} 秒" if total is not None else ""]
                self.status.setText(self.status.text() + "\n" + " · ".join(filter(None, parts)))

    def show_row(self, item):
        row = self.rows.get(item.get("id"))
        if row is None:
            return
        self.tasks.setItem(row, 3, QTableWidgetItem(STATE.get(item.get("state"), "")))
        reason = REASONS.get(item.get("reason"))
        if item.get("reason") == "parameter_rejected" or (
                item.get("http_status") == 400 and item.get("error_code") == "tokenhub_image_background_unsupported"):
            reason = "当前路由不接受透明背景参数 · 改用网关默认 · 更换模型"
        if item.get("reason") == "rate_limited" and item.get("rate_limit_explicit"):
            reason = "网关明确报告限流（429）"
        elapsed = item.get("elapsed_seconds")
        label = " · ".join(value for value in (reason, f"{elapsed:.1f} 秒" if isinstance(elapsed, (int, float)) else None) if value)
        if item.get("provider_request_id"):
            self.tasks.item(row, 3).setToolTip(f"网关请求编号：{item['provider_request_id']}")
        self.tasks.setItem(row, 4, QTableWidgetItem(label))

    def show_status(self, status):
        self.last = status
        for item in status.get("requests", []):
            self.show_row(item)
        counts = status.get("counts", {})
        count_text = '　'.join(f'{STATE[key]} {counts.get(key, 0)}' for key in ('pending', 'sending', 'done', 'failed', 'uncertain'))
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
        if not self.events.empty():
            updating = True
        else:
            updating = False
        for _ in range(200):
            try:
                event = self.events.get_nowait()
            except Empty:
                break
            if "counts" in event:
                self.show_status(event)
            if isinstance(event.get("state"), dict):
                self.show_row(event["state"])
        last = getattr(self, "last", None)
        if not updating and last and last.get("scheduler", {}).get("state") == "cooldown":
            # 计时刷新只更新显示，所有派发继续由调度器控制。
            self.show_status({key: value for key, value in last.items() if key != "requests"})


def build_submit(window, page):
    page.submit = SubmitController(window, page)

