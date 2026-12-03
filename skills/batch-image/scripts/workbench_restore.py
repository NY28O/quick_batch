"""检测批次回图、恢复所选图片，并把恢复稿交给另保存区域。"""

from collections import defaultdict
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QObject, QRect, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFrame, QHBoxLayout, QHeaderView, QLabel,
                               QMenu, QProgressBar, QPushButton, QSizePolicy, QSplitter, QStyle,
                               QStyledItemDelegate, QStyleOptionViewItem, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from batch_image.restore_run import compare_run, detect_batch, list_batch_image_groups, restore_run
from batch_image.workbench import list_batch_choices, list_workbench_runs
from workbench_export import DesktopImage, _preview


class _RestoreProgress(QObject):
    tick = Signal(int, int, int)
    verified = Signal(int, int, int)


_DETAIL = Qt.ItemDataRole.UserRole + 1
_THUMBNAILS = Qt.ItemDataRole.UserRole + 2
_STATUS_NOTE = Qt.ItemDataRole.UserRole + 3
_STATUS_COLOR = Qt.ItemDataRole.UserRole + 4
_GROUP_ROW = Qt.ItemDataRole.UserRole + 5


class _ResultsDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        result = super().sizeHint(option, index)
        if not index.parent().isValid():
            result.setHeight(90)
        elif index.data(Qt.ItemDataRole.DecorationRole):
            result.setHeight(55)
        return result

    def paint(self, painter, option, index):
        subtitle = index.siblingAtColumn(0).data(_DETAIL)
        if index.parent().isValid() or subtitle is None:
            super().paint(painter, option, index)
            return
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = option.rect
        checked = index.siblingAtColumn(0).data(Qt.ItemDataRole.CheckStateRole) in (
            Qt.CheckState.Checked.value, Qt.CheckState.PartiallyChecked.value)
        painter.fillRect(rect, QColor("#202133" if checked or option.state & QStyle.StateFlag.State_Selected else "#181a21"))
        painter.setPen(QColor("#2a2d38"))
        painter.drawLine(rect.bottomLeft(), rect.bottomRight())
        label_font = QFont(option.font)
        label_font.setWeight(QFont.Weight.DemiBold)
        sub_font = QFont(option.font)
        sub_font.setPixelSize(12)
        if index.column() == 0:
            controls = QStyleOptionViewItem(option)
            self.initStyleOption(controls, index)
            controls.text = ""
            controls.icon = QIcon()
            controls.features &= ~QStyleOptionViewItem.ViewItemFeature.HasDecoration
            controls.state &= ~QStyle.StateFlag.State_Selected
            controls.state &= ~QStyle.StateFlag.State_HasFocus
            style = option.widget.style() if option.widget else QApplication.style()
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, controls, painter, option.widget)
            check = style.subElementRect(QStyle.SubElement.SE_ItemViewItemCheckIndicator, controls, option.widget)
            left = check.right() + 8 if check.isValid() else rect.left() + 6
            thumb_left = rect.left() + round(rect.width() * .51)
            title_box = QRect(left, rect.center().y() - 18, max(0, thumb_left - left - 9), 20)
            painter.setFont(label_font)
            painter.setPen(QColor("#f1f1f5"))
            title = painter.fontMetrics().elidedText(index.data() or "", Qt.TextElideMode.ElideRight, title_box.width())
            painter.drawText(title_box, Qt.AlignmentFlag.AlignVCenter, title)
            painter.setFont(sub_font)
            painter.setPen(QColor("#a0a6b7"))
            meta_box = title_box.translated(0, 21)
            meta = painter.fontMetrics().elidedText(subtitle, Qt.TextElideMode.ElideRight, meta_box.width())
            painter.drawText(meta_box, Qt.AlignmentFlag.AlignVCenter, meta)
            thumbs = index.data(_THUMBNAILS) or []
            width = min(84, (rect.right() - thumb_left - 12) // max(1, len(thumbs)))
            if width >= 29:
                for thumb in thumbs:
                    frame = QRect(thumb_left, rect.center().y() - 29, width, 58)
                    painter.setBrush(QColor("#222026"))
                    pending = thumb == "读取中" if isinstance(thumb, str) else False
                    painter.setPen(QColor("#6a593d") if isinstance(thumb, str) and not pending else QColor("#444659"))
                    painter.drawRoundedRect(frame, 4, 4)
                    if isinstance(thumb, QPixmap) and not thumb.isNull():
                        img = thumb.scaled(frame.size() - QSize(2, 2), Qt.AspectRatioMode.KeepAspectRatio,
                                           Qt.TransformationMode.SmoothTransformation)
                        painter.drawPixmap(frame.center().x() - img.width() // 2, frame.center().y() - img.height() // 2, img)
                    elif isinstance(thumb, str) and width >= 47:
                        painter.setPen(QColor("#a0a6b7" if pending else "#e9c57d"))
                        painter.drawText(frame, Qt.AlignmentFlag.AlignCenter, thumb)
                    thumb_left += width + 8
        else:
            color = QColor(index.data(_STATUS_COLOR) or "#a0a6b7")
            painter.setFont(sub_font)
            msg = index.data(Qt.ItemDataRole.DisplayRole) or ""
            notice = index.data(_STATUS_NOTE) or ""
            chip = QRect(rect.left() + 5, rect.center().y() - (20 if notice else 10),
                         min(rect.width() - 10, painter.fontMetrics().horizontalAdvance(msg) + 16), 22)
            if chip.width() > 10:
                tint = QColor(color)
                tint.setAlpha(30)
                painter.setBrush(tint)
                tint.setAlpha(115)
                painter.setPen(tint)
                painter.drawRoundedRect(chip, 4, 4)
                painter.setPen(color)
                painter.drawText(chip, Qt.AlignmentFlag.AlignCenter, msg)
                if notice:
                    painter.setPen(QColor("#a0a6b7"))
                    padding = QRect(rect.left() + 6, rect.center().y() + 5, rect.width() - 10, 22)
                    text = painter.fontMetrics().elidedText(notice, Qt.TextElideMode.ElideRight, padding.width())
                    painter.drawText(padding, Qt.AlignmentFlag.AlignVCenter, text)
        painter.restore()


class _RestoreResults(QTreeWidget):
    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setColumnWidth(1, 158 if self.width() >= 670 else 130)


class _RestoreSection(QWidget):
    def resizeEvent(self, event):
        super().resizeEvent(event)
        if callback := getattr(self, "adapt", None):
            callback(self.width())


def build_restore(window, page):
    section = _RestoreSection()
    section.setObjectName("restoreSection")
    section.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
    section.setStyleSheet("QWidget#restoreSection {background:#111216;}")
    page.content.addWidget(section, 1)
    outer = QVBoxLayout(section)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(14)

    panel = QFrame()
    panel.setObjectName("restorePanel")
    panel.setStyleSheet("""
        QFrame#restorePanel { background:#181a21; border:1px solid #2a2d38; border-radius:8px; }
        QFrame#restorePanel QLabel, QFrame#restorePanel QCheckBox { background:transparent; }
        QTreeWidget#restoreResults { background:#181a21; alternate-background-color:#1b1d25;
                                    border:0; border-top:1px solid #2a2d38; border-bottom:1px solid #2a2d38;
                                    padding:0; border-radius:0; }
        QPushButton[restoreFilter="true"] { background:transparent; border:1px solid transparent; color:#a0a6b7;
                                          padding:4px 8px; font-size:12px; }
        QPushButton[restoreFilter="true"]:checked { background:#2c2d4b; border-color:#353754; color:#d1d1ff; }
    """)
    content = QVBoxLayout(panel)
    content.setContentsMargins(1, 1, 1, 1)
    content.setSpacing(0)

    choices = QHBoxLayout()
    batches, runs = QComboBox(), QComboBox()
    batches.setAccessibleName("候选批次")
    batches.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    batches.setMinimumContentsLength(12)
    batches.setMaximumWidth(250)
    batches.setMinimumWidth(120)
    batches.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    runs.setAccessibleName("提交运行")
    runs.setToolTip("运行历史：选择要查看的一次运行，或查看全部运行")
    runs.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    runs.setMinimumContentsLength(8)
    refresh = QPushButton("刷新")
    scan = QPushButton("检测本批次")
    history_runs = QPushButton("运行历史")
    run_menu = QMenu(history_runs)
    history_runs.setMenu(run_menu)
    history = QPushButton("历史批次")
    report = QPushButton("技术报告")
    report.setObjectName("quietAction")
    reports = QMenu(report)
    report.setMenu(reports)
    choices.addWidget(QLabel("当前批次"))
    choices.addWidget(batches, 1)
    choices.addWidget(scan)
    choices.addStretch(1)
    for action in (history_runs, history, report):
        choices.addWidget(action)
    choices_more = QPushButton("历史与报告")
    choices_menu = QMenu(choices_more)
    choices_more.setMenu(choices_menu)
    choices.addWidget(choices_more)
    choices_more.hide()
    refresh.setParent(panel)
    refresh.hide()
    runs.setParent(panel)
    runs.hide()
    outer.addLayout(choices)

    tree = _RestoreResults()
    tree.setObjectName("restoreResults")
    tree.setAccessibleName("模型回图与检测结果")
    tree.setRootIsDecorated(True)
    tree.setHeaderHidden(True)
    tree.setHeaderLabels(("模型回图", "检测结果"))
    tree.setIconSize(QSize(76, 48))
    tree.setIndentation(16)
    tree.setMinimumHeight(115)
    tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
    tree.setItemDelegate(_ResultsDelegate(tree))
    tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
    tree.header().setStretchLastSection(False)
    row_filter = QComboBox()
    for title, key in (("全部结果", "all"), ("仅看缺口", "gap"), ("无需对齐", "unaligned")):
        row_filter.addItem(title, key)
    row_filter.setAccessibleName("有效结果筛选")
    row_filter.setParent(panel)
    row_filter.hide()
    heading = QHBoxLayout()
    heading.setContentsMargins(15, 9, 12, 9)
    title = QLabel("有效结果")
    title.setObjectName("paneTitle")
    title.setStyleSheet("font-size: 16px; font-weight: 650;")
    heading.addWidget(title, 1)
    filter_tabs = []
    for index in range(row_filter.count()):
        tab = QPushButton(row_filter.itemText(index))
        tab.setCheckable(True)
        tab.setProperty("restoreFilter", True)
        tab.clicked.connect(lambda _=False, n=index: row_filter.setCurrentIndex(n))
        heading.addWidget(tab)
        filter_tabs.append(tab)
    def check_tabs(index):
        for number, tab in enumerate(filter_tabs):
            tab.setChecked(index == number)
    row_filter.currentIndexChanged.connect(check_tabs)
    check_tabs(0)
    content.addLayout(heading)
    content.addWidget(tree, 1)

    actions = QHBoxLayout()
    actions.setContentsMargins(12, 8, 12, 8)
    pick_all = QPushButton("全选")
    clear = QPushButton("清空")
    note = QLabel("选择批次后检查或恢复回图。")
    note.setTextFormat(Qt.TextFormat.PlainText)
    note.setWordWrap(True)
    note.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
    view = QPushButton("查看图片")
    compare = QPushButton("并排对照")
    dark = QCheckBox("深色底")
    restore = QPushButton("恢复所选图片")
    restore.setObjectName("primary")
    more = QPushButton("更多")
    menu = QMenu(more)
    more.setMenu(menu)
    menu_all = menu.addAction(pick_all.text())
    menu_clear = menu.addAction(clear.text())
    menu_compare = menu.addAction("并排对照（深色底）")
    for action in (pick_all, clear, dark):
        action.setParent(panel)
        action.hide()
    for action in (note, more, view, compare, restore):
        actions.addWidget(action, int(action is note))
    content.addLayout(actions)

    splitter = QSplitter(Qt.Orientation.Horizontal)
    splitter.setObjectName("restoreSplitter")
    splitter.setChildrenCollapsible(False)
    splitter.setHandleWidth(12)
    splitter.addWidget(panel)
    splitter.setCollapsible(0, False)
    splitter.setStretchFactor(0, 1)
    page.restore_splitter = splitter
    outer.addWidget(splitter, 1)

    status_card = QFrame()
    status_card.setObjectName("restoreStatus")
    status_card.setStyleSheet("""
        QFrame#restoreStatus { background:#181a21; border:1px solid #2a2d38; border-radius:8px; }
        QFrame#restoreStatus QLabel { background:transparent; }
        QPushButton#restoreStop { background:#30242a; color:#edbec4; border-color:#68474e; }
        QPushButton#restoreStop:disabled { background:#23242e; color:#a0a6b7; border-color:#393d4b; }
    """)
    status_bar = QHBoxLayout(status_card)
    status_bar.setContentsMargins(15, 11, 14, 11)
    status_body = QVBoxLayout()
    status_body.setSpacing(4)
    progress_text = QLabel("已处理 0 / 0  ·  成功 0  ·  异常 0  ·  预计剩余 —")
    progress_text.setObjectName("restoreProgressText")
    progress_text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    progress_text.setWordWrap(True)
    progress_bar = QProgressBar()
    progress_bar.setObjectName("restoreProgress")
    progress_bar.setTextVisible(False)
    progress_bar.setFixedHeight(7)
    progress_bar.setStyleSheet("QProgressBar {background:#2a2d38; border:0; border-radius:3px;}"
                               "QProgressBar::chunk {background:#7778ec; border-radius:3px;}")
    read_progress = QLabel("图片读取：已读 0 / 0 张")
    read_progress.setObjectName("restoreReadProgress")
    read_progress.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    read_bar = QProgressBar()
    read_bar.setObjectName("restoreReadBar")
    read_bar.setAccessibleName("图片读取进度")
    read_bar.setTextVisible(False)
    read_bar.setFixedHeight(4)
    read_bar.setRange(0, 1)
    read_bar.setValue(0)
    read_bar.setStyleSheet("QProgressBar {background:#2a2d38; border:0; border-radius:2px;}"
                           "QProgressBar::chunk {background:#65b5a3; border-radius:2px;}")
    status_body.addWidget(read_progress)
    status_body.addWidget(read_bar)
    status_body.addWidget(progress_text)
    status_body.addWidget(progress_bar)
    status_bar.addLayout(status_body, 1)
    stop_button = QPushButton("停止恢复")
    stop_button.setObjectName("restoreStop")
    stop_button.setEnabled(False)
    stop_button.setToolTip("停止后保留已完成结果")
    stop_notice = QLabel("停止后保留已完成结果")
    stop_notice.setObjectName("subtle")
    stop_notice.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    stop_notice.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    status_bar.addWidget(stop_notice, 0)
    status_bar.addWidget(stop_button)
    outer.addWidget(status_card)

    def adapt(width):
        compact = width < 720
        for control in (history_runs, history, report):
            control.setVisible(not compact)
        choices_more.setVisible(compact)
        stop_notice.setVisible(not compact)

    section.adapt = adapt
    for control in (history_runs, history, report):
        control.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
    adapt(section.width())

    busy = False
    stop_recovery = None
    shown_ids = []
    run_labels = {}
    last_save_batch = object()
    current_groups = []
    picks = {}
    role = Qt.ItemDataRole.UserRole
    progress = _RestoreProgress(section)
    progress_total = 0
    started_at = 0.0
    reading_generation = 0
    list_stop = thumb_stop = None
    loading_groups = False
    thumbnails = {}
    thumbnail_items = defaultdict(list)
    thumbnail_slots = {}

    def selectable_items(root=None):
        def children(parent):
            for i in range(parent.childCount()):
                item = parent.child(i)
                if item.data(0, role) and item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                    yield item
                yield from children(item)
        return children(root if root is not None else tree.invisibleRootItem())

    def update_group_check(parent):
        items = list(selectable_items(parent))
        if parent.data(0, _GROUP_ROW) is None or not items:
            return
        parent.setFlags(parent.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        chosen = sum(child.checkState(0) == Qt.CheckState.Checked for child in items)
        parent.setCheckState(0, Qt.CheckState.Checked if chosen == len(items) else
                             Qt.CheckState.PartiallyChecked if chosen else Qt.CheckState.Unchecked)

    def selected():
        return [item.data(0, role) for item in selectable_items() if item.checkState(0) == Qt.CheckState.Checked]

    def sync_save_selection():
        if set_selection := getattr(page, "set_result_selection", None):
            set_selection(selected())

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
        rows = selected()
        has_rows = next(selectable_items(), None) is not None
        restore.setEnabled(not busy and any(row["selected"] and row["needs_alignment"] for row in rows))
        compare.setEnabled(not busy and any(row["selected"] for row in rows))
        clear.setEnabled(not busy and bool(rows))
        row = tree.currentItem().data(0, role) if tree.currentItem() else None
        view.setEnabled(not busy and bool(row and row["selected"]))
        has_groups = not busy and not loading_groups
        for control in (dark, row_filter, *filter_tabs):
            control.setEnabled(has_groups)
        for control in (batches, runs, refresh, history_runs):
            control.setEnabled(not busy)
        tree.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, busy)
        tree.setFocusPolicy(Qt.FocusPolicy.NoFocus if busy else Qt.FocusPolicy.StrongFocus)
        if busy and tree.hasFocus():
            tree.clearFocus()
        pick_all.setEnabled(not busy and has_rows)
        menu_all.setEnabled(pick_all.isEnabled())
        menu_clear.setEnabled(clear.isEnabled())
        menu_compare.setEnabled(compare.isEnabled())
        scan.setEnabled(has_groups and bool(shown_ids))
        report.setEnabled(not busy and bool(report_paths()))
        choices_more.setEnabled(not busy)

    def update_note(text=None):
        note.setText(text if text is not None else f"已选 {len(selected())} 张")

    def remove_check(item):
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)

    def preview_path(row):
        return row["raw_path"] if row["selected"] else row["restored_path"]

    def image_key(row):
        return (row["run_id"], row["id"]) if preview_path(row) else None

    def draw_slots(item):
        slots = thumbnail_slots.get(id(item), ())
        item.setData(0, _THUMBNAILS, [thumbnails.get(value, "读取中") if isinstance(value, tuple) else value
                                      for value in slots])

    def bind_slots(item, slots):
        thumbnail_slots[id(item)] = slots
        for key in slots:
            if isinstance(key, tuple):
                thumbnail_items[key].append((item, True))
        draw_slots(item)

    def paint_thumbnail(key, value):
        thumbnails[key] = value
        was_blocked = tree.blockSignals(True)
        try:
            for item, is_summary in thumbnail_items.get(key, ()):
                if is_summary:
                    draw_slots(item)
                elif not isinstance(value, str):
                    item.setIcon(0, QIcon(value))
                else:
                    item.setToolTip(0, f"{item.toolTip(0)}\n{value}")
        finally:
            tree.blockSignals(was_blocked)

    def show_images(groups):
        tree.blockSignals(True)
        tree.clear()
        thumbnail_items.clear()
        thumbnail_slots.clear()
        batch = batches.currentData()
        all_runs = runs.currentData() is None and len(shown_ids) > 1

        def add_image(parent, row, *, keep_name=False):
            available = row["selected"]
            restore_only = not available and bool(row["restored_path"])
            state = row.get("detection_status", "pending")
            if not available:
                state = "restore_only" if restore_only else "missing"
            elif not row["needs_alignment"]:
                state = "no_alignment"
            label, color = {
                "passed": ("通过", "#a4dbb9"),
                "anomaly": ("技术告警", "#efc982"),
                "missing": ("回图不可用", "#adb0be"),
                "restore_only": ("仅恢复稿可另保存", "#bfc2f5"),
                "no_alignment": ("无需对齐恢复", "#bfc2f5"),
            }.get(state, ("未检测", "#adb0be"))
            raw = row.get("raw_path")
            filename = row["restored_path"] if restore_only else raw
            display = row["source_name"]
            if filename and not keep_name:
                display += f" / {Path(filename).name}"
            if all_runs and not keep_name:
                display += f"  ·  {row['run_id'][:8]}"
            item = QTreeWidgetItem(parent, (display, label))
            key = (row["run_id"], row["id"])
            item.setData(0, role, row)
            item.setToolTip(0, filename or display)
            item.setToolTip(1, "；".join((row.get("detection_diagnostics") or {}).get("issues", ())))
            item.setForeground(1, QColor(color))
            key_for_thumbnail = image_key(row)
            if key_for_thumbnail is not None and not keep_name:
                thumbnail_items[key_for_thumbnail].append((item, False))
                value = thumbnails.get(key_for_thumbnail)
                if isinstance(value, QPixmap):
                    item.setIcon(0, QIcon(value))
            if available or restore_only:
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(0, Qt.CheckState.Checked if picks.get((batch, *key), True)
                                   else Qt.CheckState.Unchecked)
            else:
                remove_check(item)
            if keep_name:
                subtitle = row["group_name"] or "逐张改图"
                item.setData(0, _DETAIL, f"{subtitle} · {row['task_id'].upper()}")
                item.setData(1, _STATUS_COLOR, color)
                if not row["needs_alignment"]:
                    item.setData(1, _STATUS_NOTE, "可查看、另保存")
                elif all_runs:
                    item.setData(1, _STATUS_NOTE, f"独立运行 · {row['run_id'][:8]}")
                if key_for_thumbnail is not None:
                    bind_slots(item, [key_for_thumbnail])
            return item

        for group in sorted(groups, key=lambda g: ({"edit": 0, "shared": 1, "text": 2}.get(g["group_kind"], 3),
                                                   g["task_id"])):
            valid, old, gap = group["valid"], group["history"], group["gap"]
            if row_filter.currentData() == "gap" and not gap:
                continue
            if row_filter.currentData() == "unaligned" and group["needs_alignment"]:
                continue
            if len(valid) == 1 and not old and not gap:
                item = add_image(tree, valid[0], keep_name=True)
                if group["group_kind"] == "shared" and len(group["run_ids"]) == 1:
                    item.setText(1, "独立运行")
                    item.setData(1, _STATUS_NOTE, "1 张有效回图")
                    item.setData(1, _STATUS_COLOR, "#bfc2f5")
                continue
            rerun = len(group["run_ids"]) > 1
            status = (f"缺 {gap} 张" if gap else "已补齐" if rerun and old else "有效")
            summary = f"{len(valid)} / {group['expected']} 张 · {status}"
            parent = QTreeWidgetItem(tree, (group["source_name"], summary))
            remove_check(parent)
            parent.setData(0, _GROUP_ROW, True)
            parent.setForeground(1, QColor("#eac480" if gap else "#a4dbb9"))
            subtitle = group["group_name"] or group["task_id"]
            chain = "同一重跑链 " if rerun else ""
            parent.setData(0, _DETAIL, f"{subtitle} · {chain}{group['task_id'].upper()}")
            slots = [image_key(row) for row in (*valid, *old) if preview_path(row)][:2]
            if gap and len(slots) < 2:
                slots.append(f"缺 {gap} 张")
            bind_slots(parent, slots)
            parent.setData(1, _STATUS_COLOR, "#edc479" if gap else "#a4dbb9")
            parent.setData(1, _STATUS_NOTE, "有效回图保留" if gap and valid else
                           (f"旧缺图 {len(old)} 项（已收起）" if old and not gap else ""))
            for row in valid:
                add_image(parent, row)
            for row in old:
                if row["restored_path"]:
                    add_image(parent, row)
            unavailable = [row for row in old if not row["restored_path"]]
            if unavailable:
                earlier = QTreeWidgetItem(parent, ("旧缺图" if not gap else "缺图记录", f"{len(unavailable)} 项"))
                remove_check(earlier)
                for row in unavailable:
                    add_image(earlier, row)
                earlier.setExpanded(False)
            parent.setExpanded(any(row["restored_path"] and not row["selected"] for row in old))
            update_group_check(parent)
        tree.blockSignals(False)
        title.setText(f"有效结果 · {sum(len(group['valid']) for group in groups)} 张")
        sync_save_selection()

    def selected_runs():
        run = runs.currentData()
        return [run] if run else list(shown_ids)

    def reset_reading():
        nonlocal reading_generation, list_stop, thumb_stop
        reading_generation += 1
        for job in (list_stop, thumb_stop):
            if job is not None:
                job.set()
        list_stop = thumb_stop = None
        thumbnails.clear()
        return reading_generation

    def verify_progress(token, processed, total):
        if token == reading_generation and (loading_groups or busy):
            read_progress.setText(f"正在核对图片：{processed} / {total} 张")
            read_bar.setRange(0, max(1, total))
            read_bar.setValue(processed)

    def read_rows(batch, run_ids, stop, token):
        return list_batch_image_groups(batch, run_ids, stop,
                                       on_verify=lambda done, total: progress.verified.emit(token, done, total))

    def load_thumbnails(groups, token):
        rows = [row for group in groups for row in (*group["valid"], *group["history"])]
        sources = {image_key(row): DesktopImage(row["id"], row["task_id"], Path(preview_path(row)), "present")
                   for row in rows if preview_path(row)}
        failures = sum(not preview_path(row) and bool(row["raw_path"]) for row in rows)
        total = len(sources) + failures
        loaded = 0
        pending = list(sources.items())

        def label():
            extra = f"  ·  失败 {failures} 张" if failures else ""
            read_progress.setText(f"图片读取：已读 {loaded} / {total} 张{extra}")
            read_bar.setRange(0, max(1, total))
            read_bar.setValue(loaded + failures)

        def schedule(start):
            nonlocal thumb_stop, loaded, failures
            if token != reading_generation or start >= len(pending):
                return
            chunk = pending[start:start + 12]

            def work(stop):
                return [(key, _preview(source)) for key, source in chunk if not stop.is_set()]

            def done(images):
                nonlocal loaded, failures
                if token != reading_generation:
                    return
                for key, image in images:
                    if image.isNull():
                        failures += 1
                        paint_thumbnail(key, "读取失败")
                    else:
                        loaded += 1
                        paint_thumbnail(key, QPixmap.fromImage(image))
                label()
                schedule(start + len(chunk))

            def failed(_):
                nonlocal failures
                if token != reading_generation:
                    return
                for key, _ in chunk:
                    paint_thumbnail(key, "读取失败")
                failures += len(chunk)
                label()
                schedule(start + len(chunk))

            thumb_stop = window.run_job(work, done, failed)

        label()
        schedule(0)

    def show_result(result, message=None):
        nonlocal current_groups
        current_groups, failures = result["groups"], result["errors"]
        show_images(current_groups)
        load_thumbnails(current_groups, reading_generation)
        if failures:
            warning = f"{len(failures)} 次运行无法读取"
            update_note(f"{message} · {warning}" if message else f"{warning} · {failures[0]}")
        else:
            update_note(message)

    def run_job(worker, success, message, on_failure=None):
        nonlocal busy
        busy = True
        sync()
        update_note(message)

        def failed(reason):
            nonlocal busy
            busy = False
            if on_failure is not None:
                on_failure()
            update_note(reason)
            sync()

        def done(value):
            nonlocal busy
            busy = False
            success(value)
            sync()

        job = window.run_job(worker, done, failed)
        if job is None:
            busy = False
            sync()
        return job

    def load_images():
        nonlocal current_groups, list_stop, loading_groups
        token = reset_reading()
        current_groups = []
        tree.clear()
        loading_groups = False
        batch, ids = batches.currentData(), selected_runs()
        if batch is None or not ids:
            show_images([])
            update_note("该批次还没有提交运行。")
            read_progress.setText("图片读取：已读 0 / 0 张")
            read_bar.setRange(0, 1)
            read_bar.setValue(0)
            sync()
            return
        sync_save_selection()
        loading_groups = True
        read_progress.setText("正在读取图片登记…")
        read_bar.setRange(0, 0)
        update_note("正在读取回图…")
        sync()

        def done(result):
            nonlocal loading_groups
            if token != reading_generation:
                return
            loading_groups = False
            show_result(result)
            sync()

        def failed(message):
            nonlocal loading_groups
            if token != reading_generation:
                return
            loading_groups = False
            read_progress.setText("图片读取失败")
            read_bar.setRange(0, 1)
            read_bar.setValue(0)
            update_note(message)
            sync()

        list_stop = window.run_job(lambda stop: read_rows(Path(batch), ids, stop, token), done, failed)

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
        for path, candidate, label, _ in list_batch_choices(window.workspace):
            batches.addItem(f"{label}  ·  {len(candidate['selected'])} 项", str(path))
        if (index := batches.findData(old)) >= 0:
            batches.setCurrentIndex(index)
        batches.blockSignals(False)
        load_runs()

    def remember(item, column):
        if column != 0 or not item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
            return
        state = item.checkState(0) != Qt.CheckState.Unchecked
        tree.blockSignals(True)
        if item.data(0, _GROUP_ROW):
            for child in selectable_items(item):
                remember_row(child, state)
        else:
            remember_row(item, state)
            if parent := item.parent():
                update_group_check(parent)
        tree.blockSignals(False)
        sync_save_selection()
        update_note()
        sync()

    def remember_row(item, checked):
        item.setCheckState(0, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        row = item.data(0, role)
        picks[(batches.currentData(), row["run_id"], row["id"])] = checked

    def mark_visible(checked):
        tree.blockSignals(True)
        for item in selectable_items():
            remember_row(item, checked)
        for index in range(tree.topLevelItemCount()):
            update_group_check(tree.topLevelItem(index))
        tree.blockSignals(False)
        sync_save_selection()
        update_note()
        sync()

    def detect():
        batch, run_ids = Path(batches.currentData()), selected_runs()
        token = reset_reading()

        def work(stop):
            result = detect_batch(batch, stop_event=stop)
            return result, read_rows(batch, run_ids, stop, token)

        def done(value):
            result, rows = value
            show_result(rows, detection_note(result))

        run_job(work, done, "正在检测本批次的回图…")

    def process(is_comparison):
        nonlocal stop_recovery, progress_total, started_at
        batch, run_ids = Path(batches.currentData()), selected_runs()
        token = reset_reading()
        selected_by_run = defaultdict(list)
        for row in selected():
            if row["selected"] and (is_comparison or row["needs_alignment"]):
                selected_by_run[row["run_id"]].append(row["id"])
        dark_mode = dark.isChecked()
        if not is_comparison:
            progress_total = sum(map(len, selected_by_run.values()))
            started_at = monotonic()
            progress_bar.setRange(0, max(1, progress_total))
            progress_update(0, 0, 0)

        def work(stop):
            results, errors = [], []
            processed = successful = anomalies = 0

            def update(result):
                nonlocal processed, successful, anomalies
                processed += 1
                if result["status"] == "passed":
                    successful += 1
                else:
                    anomalies += 1
                progress.tick.emit(processed, successful, anomalies)

            for run, ids in selected_by_run.items():
                if stop.is_set():
                    break
                try:
                    if is_comparison:
                        results.extend(compare_run(batch, run, ids, stop_event=stop, dark=dark_mode))
                    else:
                        before = processed
                        results.extend(restore_run(batch, run, ids, stop_event=stop, on_progress=update))
                except (OSError, ValueError) as exc:
                    errors.append(f"{run[:8]}：{exc}")
                    if not is_comparison:
                        remaining = len(ids) - (processed - before)
                        processed += remaining
                        anomalies += remaining
                        progress.tick.emit(processed, successful, anomalies)
            return results, errors, read_rows(batch, run_ids, None, token), stop.is_set()

        def done(value):
            results, errors, rows, stopped = value
            if not is_comparison:
                finish_progress("已停止" if stopped else "已完成")
            path_key = "comparison_path" if is_comparison else "restored_path"
            paths = [row[path_key] for row in results if row.get(path_key)]
            generated = len(paths)
            failed = len(results) - generated
            message = (f"已生成 {generated} 份对照" if is_comparison else f"已有 {generated} 张恢复稿可另保存")
            if failed:
                message += f" · {failed} 张未生成"
            if errors:
                message += f" · {len(errors)} 次运行失败（{errors[0]}）"
            if stopped:
                message = f"已停止 · {message}"
            show_result(rows, message)
            if is_comparison and paths:
                locations = {Path(p).parent.parent for p in paths}
                location = next(iter(locations)) if len(locations) == 1 else batch / "runs"
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(location)))
            if not is_comparison and generated and (refresh_save := getattr(page, "refresh_save", None)):
                refresh_save()

        job = run_job(work, done, "正在生成并排对照…" if is_comparison else "正在恢复所选图片…",
                      None if is_comparison else lambda: finish_progress("恢复中断"))
        if not is_comparison:
            stop_recovery = job
            stop_button.setEnabled(job is not None)

    def progress_update(processed, successful, anomalies):
        pending = progress_total - processed
        if not pending:
            eta = "0 秒"
        elif processed:
            seconds = round((monotonic() - started_at) * pending / processed)
            eta = f"{seconds} 秒" if seconds < 60 else f"{seconds // 60} 分 {seconds % 60} 秒"
        else:
            eta = "计算中"
        progress_text.setText(f"恢复中  ·  已处理 {processed} / {progress_total}  ·  成功 {successful}  ·  异常 {anomalies}"
                              f"  ·  预计剩余 {eta}")
        progress_bar.setValue(processed)

    def finish_progress(label):
        nonlocal stop_recovery
        stop_recovery = None
        stop_button.setEnabled(False)
        stats, _, _ = progress_text.text().removeprefix("恢复中  ·  ").partition("  ·  预计剩余")
        progress_text.setText(f"{label}  ·  {stats}  ·  预计剩余 —")

    def stop_processing():
        if stop_recovery is not None:
            stop_recovery.set()
            stop_button.setEnabled(False)
            update_note("即将停止，已完成的结果会保留。")

    def filter_groups():
        show_images(current_groups)
        update_note()
        sync()

    def open_image(item=None):
        item = item if isinstance(item, QTreeWidgetItem) else tree.currentItem()
        if item and (row := item.data(0, role)) and row.get("selected"):
            QDesktopServices.openUrl(QUrl.fromLocalFile(row["raw_path"]))

    def fill_reports():
        reports.clear()
        for title, path in report_paths():
            action = reports.addAction(title)
            action.triggered.connect(lambda _checked=False, p=path: QDesktopServices.openUrl(QUrl.fromLocalFile(str(p))))

    def fill_runs():
        run_menu.clear()
        for index in range(runs.count()):
            action = run_menu.addAction(runs.itemText(index))
            action.setCheckable(True)
            action.setChecked(index == runs.currentIndex())
            action.triggered.connect(lambda _checked=False, n=index: runs.setCurrentIndex(n))
        run_menu.addSeparator()
        run_menu.addAction("刷新批次", load_batches)

    def fill_choices_menu():
        choices_menu.clear()
        fill_runs()
        fill_reports()
        choices_menu.addMenu(run_menu).setText("运行历史")
        choices_menu.addAction("历史批次", lambda: history.click())
        choices_menu.addMenu(reports).setText("技术报告")

    def compare_dark():
        dark.setChecked(True)
        process(True)
        dark.setChecked(False)

    batches.currentIndexChanged.connect(load_runs)
    runs.currentIndexChanged.connect(load_images)
    refresh.clicked.connect(load_batches)
    scan.clicked.connect(detect)
    history.clicked.connect(lambda: getattr(page, "open_save_history", lambda: None)())
    tree.itemChanged.connect(remember)
    tree.currentItemChanged.connect(lambda *_: sync())
    tree.itemDoubleClicked.connect(lambda item, _: open_image(item))
    view.clicked.connect(open_image)
    row_filter.currentIndexChanged.connect(filter_groups)
    pick_all.clicked.connect(lambda: mark_visible(True))
    clear.clicked.connect(lambda: mark_visible(False))
    restore.clicked.connect(lambda: process(False))
    compare.clicked.connect(lambda: process(True))
    menu_all.triggered.connect(lambda: mark_visible(True))
    menu_clear.triggered.connect(lambda: mark_visible(False))
    menu_compare.triggered.connect(compare_dark)
    run_menu.aboutToShow.connect(fill_runs)
    choices_menu.aboutToShow.connect(fill_choices_menu)
    progress.tick.connect(progress_update, Qt.ConnectionType.QueuedConnection)
    progress.verified.connect(verify_progress, Qt.ConnectionType.QueuedConnection)
    stop_button.clicked.connect(stop_processing)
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
