"""按当前批次、全部批次或旧批次选择图片并另保存。"""

from collections import Counter, OrderedDict
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
import sys
from types import SimpleNamespace

from PIL import Image
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QIcon, QImage, QImageReader, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QScrollArea, QSizePolicy,
    QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from batch_image.catalog import BatchEntry, discover_batches
from batch_image.catalog_workspace import GROUP
from batch_image.export import export_results, get_image
from batch_image.workbench_resources import _open_plain, copy_artifacts, export_legacy_with_registration, list_resources


PAGE_SIZE = 24
THUMBNAIL_SIZE = QSize(168, 106)
USER_ROLE = Qt.ItemDataRole.UserRole


@dataclass(frozen=True)
class DesktopImage:
    artifact_id: str
    task_id: str
    source: Path
    state: str
    note: str = ""

    @property
    def group(self):
        match = GROUP.match(self.task_id)
        return int(match.group(1)) if match else None


def open_desktop_batches(workspace, kind):
    resources = list_resources(workspace, verify_content=False)
    by_run = {}
    # 导出列表读取登记，不要求原始身份仍匹配；导出不受技术结论约束。
    for row in resources["items"]:
        if row["kind"] != kind or row["status"] not in ("present", "replaced"):
            continue
        folder = Path(row["batch"])
        by_run.setdefault(folder, []).append(DesktopImage(
            row["id"], row["source"]["task_id"], Path(row["path"]), row["status"],
            "文件已变动" if row["status"] == "replaced" else "可导出",
        ))
    batches = tuple(BatchEntry(folder, folder.name, 0, tuple(images))
                    for folder, images in reversed(tuple(by_run.items())))
    return SimpleNamespace(batches=batches, skipped=len(resources["skipped"]))


def open_legacy_batches(root, extra=()):
    return discover_batches(root, extra)


def copy_legacy_selection(images, target, thumbnails, workspace=None):
    batches = list(dict.fromkeys(image.batch for image in images))
    wanted = [(image.batch, image.task_id, image.relative, image.sha256) for image in images]
    def write():
        return export_results(SimpleNamespace(batches=batches, selected_images=wanted, output_dir=target,
                                              preview=False, thumbnails=thumbnails, no_gallery=not thumbnails))

    if workspace is not None:
        return export_legacy_with_registration(workspace, batches, target, write)
    return write()


def _default_runs():
    base = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[3]
    return base / "runs"


class _Gallery(QScrollArea):
    """只为当前页创建控件，随实际宽度重新排列。"""

    def __init__(self):
        super().__init__()
        self.setObjectName("exportGallery")
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.grid_host = QWidget()
        self.grid = QGridLayout(self.grid_host)
        self.grid.setContentsMargins(0, 0, 5, 0)
        self.grid.setSpacing(8)
        self.grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.setWidget(self.grid_host)
        self.cards = {}

    def set_cards(self, cards):
        for card in self.cards.values():
            self.grid.removeWidget(card)
            card.hide()
            card.setParent(None)
            card.deleteLater()
        self.cards = cards
        self.reflow()
        self.verticalScrollBar().setValue(0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reflow()

    def reflow(self):
        width = self.viewport().width()
        columns = max(1, min(6, width // (100 if width < 260 else 120)))
        columns = min(columns, max(1, len(self.cards)))
        for i in range(6):
            self.grid.setColumnStretch(i, int(i < columns))
        for i, card in enumerate(self.cards.values()):
            self.grid.addWidget(card, i // columns, i % columns)
            cell_width = max(0, (width - 8 * columns) // columns - 10)
            card.setIconSize(QSize(min(168, cell_width), min(106, cell_width)))
            card.setFixedHeight(125 if cell_width < 100 else 146)


def _text(text, name=None):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    if name:
        label.setObjectName(name)
    return label


def _button(text, name, parent=None):
    button = QPushButton(text, parent)
    button.setObjectName(name)
    return button


def _short(text, limit):
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _image_key(image):
    if isinstance(image, DesktopImage):
        return image.artifact_id
    return image.batch, image.task_id, image.relative, image.sha256


def _preview(image):
    try:
        if isinstance(image, DesktopImage):
            with _open_plain(image.source) as stream:
                payload = stream.read()
        else:
            _, payload, reason = get_image(SimpleNamespace(folder=image.batch), image.task_id,
                                           {"path": image.relative, "sha256": image.sha256})
            if reason:
                return QImage()
        buffer = QBuffer()
        buffer.setData(QByteArray(payload))
        buffer.open(QIODevice.OpenModeFlag.ReadOnly)
        reader = QImageReader(buffer)
        size = reader.size()
        if size.isValid():
            if size.width() > THUMBNAIL_SIZE.width() or size.height() > THUMBNAIL_SIZE.height():
                reader.setScaledSize(size.scaled(THUMBNAIL_SIZE, Qt.AspectRatioMode.KeepAspectRatio))
            decoded = reader.read()
            if not decoded.isNull():
                return decoded
        with Image.open(BytesIO(payload)) as fallback:
            fallback.thumbnail((THUMBNAIL_SIZE.width(), THUMBNAIL_SIZE.height()))
            rgba = fallback.convert("RGBA")
            return QImage(rgba.tobytes(), rgba.width, rgba.height, QImage.Format.Format_RGBA8888).copy()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return QImage()


class ExportPanel(QWidget):
    def __init__(self, window, page, *, compact=False):
        super().__init__(page)
        self.window = window
        self.root = _default_runs()
        self.extra = list(window.legacy_batches)
        self.visible_batches = {}
        self.active = {}
        self.picks = {}
        self.targets = {}
        self.current_page = 0
        self.filtered = ()
        self.loading = self.exporting = False
        self.pending_refresh = False
        self.save_batch = None
        self.cache = OrderedDict()
        self.thumbnail_generation = 0
        self.thumbnail_stop = None
        self.catalog = {}
        self.compact = compact
        self.result_picks = ()
        self.result_labels = {}
        self.icon_queue = QTimer(self)
        self.icon_queue.setSingleShot(True)
        self.icon_queue.setInterval(30)
        self.icon_queue.timeout.connect(self.load_thumbnails)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        heading = QHBoxLayout()
        heading.addWidget(_text("图片另保存", "saveHeading"), 1)
        if not compact:
            heading.addWidget(_text("范围"))
        self.save_scope = QComboBox()
        self.save_scope.setObjectName("saveScope")
        self.save_scope.setAccessibleName("另保存的批次范围")
        for title, key in (("当前批次", "current"), ("全部批次", "all"), ("旧批次", "legacy")):
            self.save_scope.addItem(title, key)
        if self.extra and not compact:
            self.save_scope.setCurrentIndex(self.save_scope.findData("legacy"))
        if compact:
            self.save_scope.setParent(self)
            self.save_scope.hide()
        else:
            heading.addWidget(self.save_scope)
        layout.addLayout(heading)
        body = QHBoxLayout()
        layout.addLayout(body, 1)
        body.setSpacing(10)

        left_layout = self.column(body, 144, 185)
        left_layout.addWidget(_text("批次", "exportHeading"))
        self.kind = QComboBox()
        self.kind.setObjectName("exportKind")
        self.kind.setAccessibleName("产物类型")
        for name, key in (("恢复稿", "restore"), ("模型原始回图", "raw")):
            self.kind.addItem(name, key)
        left_layout.addWidget(self.kind)
        self.search = QLineEdit()
        self.search.setObjectName("exportSearch")
        self.search.setPlaceholderText("搜索批次")
        self.search.setAccessibleName("搜索批次")
        left_layout.addWidget(self.search)
        self.batches = QListWidget()
        self.batches.setObjectName("exportBatches")
        self.batches.setAccessibleName("运行批次")
        self.batches.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.batches.setMinimumWidth(0)
        left_layout.addWidget(self.batches, 1)
        self.refresh = _button("刷新", "exportRefresh")
        self.add_batch = _button("添加旧批次…", "exportAddLegacy")
        left_layout.addWidget(self.refresh)
        left_layout.addWidget(self.add_batch)

        main = self.column(body, 0, None, 1)
        self.batch_title = _text("挑选图片", "exportHeading")
        self.batch_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        main.addWidget(self.batch_title)
        self.scope = QComboBox()
        self.scope.setObjectName("exportRange")
        self.scope.setAccessibleName("图片范围")
        main.addWidget(self.scope)
        self.bounds = QWidget()
        bounds = QHBoxLayout(self.bounds)
        bounds.setContentsMargins(0, 0, 0, 0)
        bounds.setSpacing(6)
        self.start_group, self.end_group = QComboBox(), QComboBox()
        self.start_group.setObjectName("exportFirstGroup")
        self.end_group.setObjectName("exportLastGroup")
        self.start_group.setAccessibleName("起始组")
        self.end_group.setAccessibleName("结束组")
        for label, picker in (("起始组", self.start_group), ("结束组", self.end_group)):
            bounds.addWidget(_text(label))
            bounds.addWidget(picker, 1)
        main.addWidget(self.bounds)
        self.bounds.hide()
        select_row = QHBoxLayout()
        select_row.setSpacing(6)
        self.select_range = _button("全选此范围", "exportSelectRange")
        self.deselect_range = _button("取消此范围", "exportDeselectRange")
        select_row.addWidget(self.select_range)
        select_row.addWidget(self.deselect_range)
        select_row.addStretch(1)
        main.addLayout(select_row)
        self.gallery = _Gallery()
        main.addWidget(self.gallery, 1)
        self.empty = _text("没有可选图片", "subtle")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        main.addWidget(self.empty, 1)
        paging = QHBoxLayout()
        paging.setSpacing(4)
        self.prev = _button("上一页", "exportPrevious")
        self.next = _button("下一页", "exportNext")
        self.page_label = _text("", "exportPageNumber")
        self.page_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.page_label.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        paging.addWidget(self.prev)
        paging.addWidget(self.page_label, 1)
        paging.addWidget(self.next)
        main.addLayout(paging)

        details = self.column(body, 183, 225)
        review_head = QHBoxLayout()
        review_head.setSpacing(4)
        self.count = _text("已选 0 张", "exportPickedCount")
        self.clear = _button("清空已选", "exportClear")
        review_head.addWidget(self.count, 1)
        review_head.addWidget(self.clear)
        details.addLayout(review_head)
        self.review = QTreeWidget()
        self.review.setObjectName("exportReview")
        self.review.setAccessibleName("跨批次已选图片")
        self.review.setHeaderHidden(True)
        self.review.setIndentation(11)
        self.review.setIconSize(QSize(36, 36))
        self.review.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.review.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        details.addWidget(self.review, 1)
        self.remove = _button("移除选中图片", "exportRemove")
        details.addWidget(self.remove)
        details.addWidget(_text("另保存位置", "exportHeading"))
        self.destination = _text("尚未选择", "subtle")
        self.destination.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        details.addWidget(self.destination)
        self.directory = _button("选择目录…", "exportDirectory")
        details.addWidget(self.directory)
        self.overview = QCheckBox("生成缩略图总览")
        self.overview.setObjectName("exportOverview")
        self.overview.setChecked(True)
        details.addWidget(self.overview)
        self.go = _button("另保存 0 张", "exportGo")
        self.go.setProperty("exportAction", True)
        details.addWidget(self.go)
        self.notice = _text("", "subtle")
        self.notice.setWordWrap(True)
        self.notice.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        details.addWidget(self.notice)
        self.review_items = {}
        if compact:
            self.setObjectName("compactSave")
            layout.setContentsMargins(1, 1, 1, 1)
            layout.setSpacing(0)
            heading.setContentsMargins(14, 11, 14, 10)
            heading_title = heading.takeAt(0).widget()
            heading_text = QVBoxLayout()
            heading_text.setSpacing(2)
            heading_text.addWidget(heading_title)
            heading_text.addWidget(_text("按所选图片复制到目标目录", "subtle"))
            heading.addLayout(heading_text, 1)
            left_layout.parentWidget().hide()
            main.parentWidget().hide()
            details.parentWidget().setMaximumWidth(16777215)
            details.parentWidget().setProperty("exportColumn", False)
            details.setContentsMargins(14, 9, 14, 10)
            details.setSpacing(8)
            self.kind.hide()
            details.insertWidget(0, _text("图片来源", "exportHeading"))
            source_switch = QHBoxLayout()
            source_switch.setSpacing(2)
            group = QButtonGroup(self)
            for index in range(self.kind.count()):
                button = _button(self.kind.itemText(index), "exportSourceTab")
                button.setCheckable(True)
                group.addButton(button, index)
                source_switch.addWidget(button, 1)
            group.button(self.kind.currentIndex()).setChecked(True)
            group.idClicked.connect(self.kind.setCurrentIndex)
            self.kind.currentIndexChanged.connect(lambda i: group.button(i).setChecked(True))
            details.insertLayout(1, source_switch)
            self.destination.setObjectName("exportPath")
            self.directory.setText("选择…")
            details.removeWidget(self.destination)
            details.removeWidget(self.directory)
            dest_line = QHBoxLayout()
            dest_line.setSpacing(6)
            dest_line.addWidget(self.destination, 1)
            dest_line.addWidget(self.directory)
            details.insertLayout(details.indexOf(self.overview), dest_line)
            self.clear.hide()
            self.remove.hide()
            self.overview.setChecked(False)
            self.overview.hide()
            self.setMinimumWidth(186)

        self.setStyleSheet("""
            QFrame[exportColumn="true"] { border: 1px solid #30323a; border-radius: 8px; }
            QLabel#exportHeading, QLabel#exportPickedCount { font-weight: 650; }
            QLabel#saveHeading { font-size: 16px; font-weight: 700; }
            QListWidget#exportBatches::item { padding: 6px 4px; }
            QToolButton#exportCard {
                background: #191b21; border: 1px solid #343640; border-radius: 8px; padding: 5px;
            }
            QToolButton#exportCard:hover, QToolButton#exportCard:focus { border-color: #7b7df1; }
            QToolButton#exportCard:checked { background: #282842; border: 2px solid #7375e7; }
            QPushButton[exportAction="true"]:enabled { background: #5e60d4; border-color: #7375e7; color: white; }
            QPushButton[exportAction="true"]:hover { background: #6b6de1; }
            QScrollBar:vertical { background: #191b21; width: 8px; margin: 0; }
            QScrollBar::handle:vertical { background: #444653; min-height: 24px; border-radius: 4px; }
            QScrollBar::sub-line:vertical, QScrollBar::add-line:vertical { height: 0; }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: none; }
            QWidget#compactSave { background:#181a21; border:1px solid #2a2d38; border-radius:8px; }
            QWidget#compactSave QFrame, QWidget#compactSave QLabel { background:transparent; }
            QWidget#compactSave QLabel#exportPath { background:#111216; border:1px solid #333646;
                                                     padding:6px 7px; border-radius:5px; }
            QWidget#compactSave QTreeWidget#exportReview { background:#181a21; border:0; border-top:1px solid #2a2d38;
                                                           border-radius:0; padding:0; }
            QWidget#compactSave QTreeWidget#exportReview::item { min-height:44px; border-bottom:1px solid #2a2d38; }
            QPushButton#exportSourceTab { background:#14161b; color:#a0a6b7; padding:4px 3px; font-size:12px; }
            QPushButton#exportSourceTab:checked { background:#303151; border-color:#494b82; color:#e1e1ff; }
        """)
        if compact:
            self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.refresh.clicked.connect(self.update_catalog)
        self.add_batch.clicked.connect(self.pick_batch)
        self.search.textChanged.connect(self.render_batches)
        self.batches.currentItemChanged.connect(self.choose_batch)
        self.save_scope.currentIndexChanged.connect(self.change_kind)
        self.kind.currentIndexChanged.connect(self.change_kind)
        self.scope.currentIndexChanged.connect(self.apply_scope)
        self.start_group.currentIndexChanged.connect(lambda _: self.change_bounds(self.start_group, self.end_group))
        self.end_group.currentIndexChanged.connect(lambda _: self.change_bounds(self.end_group, self.start_group))
        self.select_range.clicked.connect(lambda: self.set_range(True))
        self.deselect_range.clicked.connect(lambda: self.set_range(False))
        self.prev.clicked.connect(lambda: self.move_page(-1))
        self.next.clicked.connect(lambda: self.move_page(1))
        self.clear.clicked.connect(self.clear_picks)
        self.review.currentItemChanged.connect(self.update_actions)
        self.review.verticalScrollBar().valueChanged.connect(self.schedule_thumbnails)
        self.review.itemExpanded.connect(self.schedule_thumbnails)
        self.remove.clicked.connect(self.remove_current)
        self.directory.clicked.connect(self.choose_directory)
        self.go.clicked.connect(self.export_images)
        self.add_batch.setVisible(self.active_kind == "legacy")
        self.kind.setVisible(self.active_kind != "legacy")
        self.render_batches()
        self.render_review()
        self.update_actions()

    @staticmethod
    def column(body, minimum, maximum, stretch=0):
        frame = QFrame()
        frame.setProperty("exportColumn", True)
        if minimum:
            frame.setMinimumWidth(minimum)
        if maximum is not None:
            frame.setMaximumWidth(maximum)
        column = QVBoxLayout(frame)
        column.setContentsMargins(8, 8, 8, 8)
        column.setSpacing(6)
        body.addWidget(frame, stretch)
        return column

    @property
    def active_kind(self):
        return "legacy" if self.save_scope.currentData() == "legacy" else self.kind.currentData()

    @property
    def selected(self):
        return self.picks.setdefault(self.active_kind, {})

    @property
    def selected_in_scope(self):
        selected = self.selected
        if self.save_scope.currentData() != "current":
            return selected
        return {key: entry for key, entry in selected.items() if entry[0] == self.save_batch}

    @property
    def rows(self):
        return self.catalog.get(self.active_kind, {})

    def set_save_batch(self, batch):
        batch = Path(batch) if batch is not None else None
        if batch == self.save_batch:
            return
        self.save_batch = batch
        if self.active_kind == "legacy":
            return
        for combo, key in ((self.save_scope, "current"), (self.kind, "restore")):
            combo.blockSignals(True)
            combo.setCurrentIndex(combo.findData(key))
            combo.blockSignals(False)
        self.change_kind()

    def set_result_selection(self, rows):
        """紧凑栏只显示左侧已选结果中与当前来源相符的图片。"""
        if not self.compact:
            return
        self.result_picks = rows
        if rows and all(row["selected"] and not row["needs_alignment"] for row in rows) and self.active_kind != "raw":
            self.kind.setCurrentIndex(self.kind.findData("raw"))
        if self._sync_result_picks():
            self.refresh_picks()

    def _sync_result_picks(self):
        if not self.compact:
            return False
        field = "raw_path" if self.active_kind == "raw" else "restored_path"
        self.result_labels = {Path(row[field]): row["source_name"] for row in self.result_picks
                              if row.get(field) and (field != "raw_path" or row["selected"])}
        entry = self.rows.get(self.save_batch)
        target = {image.artifact_id: (self.save_batch, image) for image in (entry.images if entry else ())
                  if image.source in self.result_labels}
        if self.selected == target:
            return False
        self.selected.clear()
        self.selected.update(target)
        return True

    def update_catalog(self):
        if self.loading or self.exporting:
            self.pending_refresh = True
            return
        self.loading = True
        self.notice.setText("正在读取批次…")
        self.notice.setToolTip("")
        self.update_actions()
        kind = self.active_kind
        extra = tuple(self.extra)

        def load(_):
            if kind == "legacy":
                return open_legacy_batches(self.root, extra)
            return open_desktop_batches(self.window.workspace, kind)

        def loaded(catalog):
            self.loading = False
            rows = {entry.path: entry for entry in catalog.batches}
            self.catalog[kind] = rows
            current = {_image_key(image): (entry.path, image) for entry in rows.values() for image in entry.images}
            selected = self.picks.setdefault(kind, {})
            for key in tuple(selected):
                if key in current:
                    selected[key] = current[key]
                else:
                    del selected[key]
            self._sync_result_picks()
            self.thumbnail_generation += 1
            if self.thumbnail_stop is not None:
                self.thumbnail_stop.set()
            self.cache.clear()
            self.render_batches()
            message = f"已找到 {len(rows)} 个批次"
            if catalog.skipped:
                message += f" · 跳过 {catalog.skipped} 项"
            if not rows and kind == "legacy":
                message = "未找到旧批次。可将批次放在 runs，或手动添加。"
            if kind != "legacy" and self.save_scope.currentData() == "current":
                message = "当前批次没有此类图片" if self.save_batch else "请先选择上方的候选批次"
                if self.save_batch in rows:
                    message = f"当前批次有 {len(rows[self.save_batch].images)} 张"
            self.notice.setText(message)
            self.update_actions()
            self.finish_refresh()

        def failed(reason):
            self.loading = False
            self.notice.setText(reason)
            self.update_actions()
            self.finish_refresh()

        if self.window.run_job(load, loaded, failed) is None:
            self.loading = False
            self.update_actions()

    def finish_refresh(self):
        if self.pending_refresh:
            self.pending_refresh = False
            self.update_catalog()

    def pick_batch(self):
        chosen = QFileDialog.getExistingDirectory(self, "选择含有 snapshot.json 的旧批次目录")
        if chosen:
            path = Path(chosen)
            if path not in self.extra:
                self.extra.append(path)
            self.active["legacy"] = path
            self.search.clear()
            self.update_catalog()

    def change_kind(self):
        self.add_batch.setVisible(self.active_kind == "legacy")
        self.kind.setVisible(self.active_kind != "legacy")
        if self.search.text():
            self.search.clear()
        else:
            self.render_batches()
        self.update_catalog()

    def render_batches(self):
        words = self.search.text().casefold().strip()
        self.batches.blockSignals(True)
        self.batches.clear()
        self.visible_batches = {}
        counts = Counter(key for key, _ in self.selected.values())
        previous = self.active.get(self.active_kind)
        first = None
        for key, entry in self.rows.items():
            if self.save_scope.currentData() == "current" and key != self.save_batch:
                continue
            if words and words not in entry.name.casefold() and words not in str(key).casefold():
                continue
            subtitle = f"{len(entry.images)} 张"
            if counts[key]:
                subtitle += f" · 已选 {counts[key]}"
            timestamp = datetime.fromtimestamp(entry.modified).strftime("%m-%d %H:%M") if entry.modified else ""
            item = QListWidgetItem(f"{entry.name}\n{subtitle}")
            item.setData(USER_ROLE, key)
            item.setToolTip("\n".join(part for part in (entry.name, timestamp, str(key)) if part))
            self.batches.addItem(item)
            self.visible_batches[key] = item
            if first is None:
                first = item
        current = self.visible_batches.get(previous, first)
        self.batches.setCurrentItem(current)
        self.batches.blockSignals(False)
        self.choose_batch(current, None, preserve=current is not None and current.data(USER_ROLE) == previous)

    def choose_batch(self, item, _=None, *, preserve=False):
        key = item.data(USER_ROLE) if item is not None else None
        entry = self.rows.get(key)
        if entry is not None:
            self.active[self.active_kind] = key
        self.batch_title.setText(entry.name if entry else "挑选图片")
        self.batch_title.setToolTip(entry.name if entry else "")
        old_scope = self.scope.currentData() if preserve else None
        old_first = self.start_group.currentData() if preserve else None
        old_last = self.end_group.currentData() if preserve else None
        for combo in (self.scope, self.start_group, self.end_group):
            combo.blockSignals(True)
            combo.clear()
        counts = Counter(image.group for image in entry.images) if entry else Counter()
        self.scope.addItem(f"全部图片 · {sum(counts.values())} 张", ("all",))
        groups = sorted(key for key in counts if key is not None)
        for group in groups:
            self.scope.addItem(f"第 {group} 组 · {counts[group]} 张", ("group", group))
            self.start_group.addItem(str(group), group)
            self.end_group.addItem(str(group), group)
        if counts[None]:
            self.scope.addItem(f"其他任务 · {counts[None]} 张", ("group", None))
        if len(groups) > 1:
            self.scope.addItem("自选组号区间", ("bounds",))
        self.start_group.setCurrentIndex(max(0, self.start_group.findData(old_first)))
        end_index = self.end_group.findData(old_last)
        self.end_group.setCurrentIndex(end_index if end_index >= 0 else self.end_group.count() - 1)
        if old_scope is not None:
            for i in range(self.scope.count()):
                if self.scope.itemData(i) == old_scope:
                    self.scope.setCurrentIndex(i)
                    break
        for combo in (self.scope, self.start_group, self.end_group):
            combo.blockSignals(False)
        self.apply_scope(reset=not preserve)
        self.render_review()

    def change_bounds(self, changed, other):
        start, end = self.start_group.currentData(), self.end_group.currentData()
        if start is not None and end is not None and start > end:
            other.blockSignals(True)
            other.setCurrentIndex(other.findData(changed.currentData()))
            other.blockSignals(False)
        self.apply_scope()

    def apply_scope(self, _=None, *, reset=True):
        item = self.batches.currentItem()
        entry = self.rows.get(item.data(USER_ROLE)) if item is not None else None
        images = entry.images if entry else ()
        choice = self.scope.currentData() or ("all",)
        self.bounds.setVisible(choice[0] == "bounds")
        if choice[0] == "group":
            images = tuple(image for image in images if image.group == choice[1])
        elif choice[0] == "bounds":
            first, last = self.start_group.currentData(), self.end_group.currentData()
            images = tuple(image for image in images if image.group is not None and first <= image.group <= last)
        self.filtered = images
        if reset:
            self.current_page = 0
        self.render_gallery()

    def move_page(self, delta):
        self.current_page += delta
        self.render_gallery()

    def render_gallery(self):
        pages = max(1, (len(self.filtered) + PAGE_SIZE - 1) // PAGE_SIZE)
        self.current_page = max(0, min(pages - 1, self.current_page))
        start = self.current_page * PAGE_SIZE
        cards = {}
        for image in self.filtered[start:start + PAGE_SIZE]:
            key = _image_key(image)
            button = QToolButton()
            button.setObjectName("exportCard")
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            button.setCheckable(True)
            button.setChecked(key in self.selected)
            button.setMinimumWidth(0)
            button.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            button.setText(f"{_short(image.task_id, 13)}\n{_short(image.source.name, 15)}")
            button.setAccessibleName(f"{image.task_id}，{image.source.name}")
            status = image.note if isinstance(image, DesktopImage) else ("可导出" if image.state == "done" else "待核查")
            button.setToolTip(f"{image.task_id}\n{image.source.name} · {status}")
            button.toggled.connect(lambda checked, target=image: self.toggle_image(target, checked))
            cards[key] = button
        self.gallery.set_cards(cards)
        self.gallery.setVisible(bool(self.filtered))
        self.empty.setVisible(not self.filtered)
        self.empty.setText("此范围没有可选图片" if self.batches.currentItem() else "选择左侧批次以查看图片")
        self.page_label.setText(f"{self.current_page + 1} / {pages} · {len(self.filtered)} 张")
        self.prev.setEnabled(self.current_page > 0)
        self.next.setEnabled(self.current_page + 1 < pages)
        self.update_actions()
        self.schedule_thumbnails()

    def toggle_image(self, image, checked):
        key = _image_key(image)
        if checked:
            self.selected[key] = (self.batches.currentItem().data(USER_ROLE), image)
        else:
            self.selected.pop(key, None)
        self.refresh_picks()

    def set_range(self, checked):
        current = self.batches.currentItem()
        if current is not None:
            batch = current.data(USER_ROLE)
            for image in self.filtered:
                key = _image_key(image)
                if checked:
                    self.selected[key] = (batch, image)
                else:
                    self.selected.pop(key, None)
            self.refresh_picks()

    def clear_picks(self):
        selected = self.selected
        for key in tuple(self.selected_in_scope):
            del selected[key]
        self.refresh_picks()

    def remove_current(self):
        item = self.review.currentItem()
        if item is not None and item.parent() is not None:
            self.selected.pop(item.data(0, USER_ROLE), None)
            self.refresh_picks()

    def refresh_picks(self):
        counts = Counter(key for key, _ in self.selected.values())
        for key, item in self.visible_batches.items():
            entry = self.rows[key]
            subtitle = f"{len(entry.images)} 张"
            if counts[key]:
                subtitle += f" · 已选 {counts[key]}"
            item.setText(f"{entry.name}\n{subtitle}")
        for key, card in self.gallery.cards.items():
            card.blockSignals(True)
            card.setChecked(key in self.selected)
            card.blockSignals(False)
        self.render_review()
        self.update_actions()

    def render_review(self):
        preserved = self.review.currentItem()
        preserved = preserved.data(0, USER_ROLE) if preserved else None
        scroll = self.review.verticalScrollBar().value()
        self.review.setUpdatesEnabled(False)
        self.review.clear()
        self.review_items = {}
        batches = {}
        for key, (path, image) in self.selected_in_scope.items():
            batches.setdefault(path, []).append((key, image))
        item = self.batches.currentItem()
        active = item.data(USER_ROLE) if item is not None else None
        for path in sorted(batches, key=lambda path: path != active):
            entry = self.rows.get(path)
            if entry is None:
                continue
            group = self.review if self.compact else QTreeWidgetItem(self.review, [f"{entry.name} · {len(batches[path])} 张"])
            if not self.compact:
                group.setToolTip(0, entry.name)
            for key, image in batches[path]:
                label = self.result_labels.get(image.source, image.task_id)
                child = QTreeWidgetItem(group, [f"{label} · {image.source.name}"])
                child.setToolTip(0, str(image.source))
                child.setData(0, USER_ROLE, key)
                self.review_items[key] = child
                if key == preserved:
                    self.review.setCurrentItem(child)
            if not self.compact:
                group.setExpanded(True)
        self.review.verticalScrollBar().setValue(scroll)
        self.review.setUpdatesEnabled(True)
        self.update_actions()
        self.schedule_thumbnails()

    def schedule_thumbnails(self, *_):
        if not self.icon_queue.isActive():
            self.icon_queue.start()

    def load_thumbnails(self):
        if self.thumbnail_stop is not None:
            self.thumbnail_stop.set()
            self.thumbnail_stop = None
        jobs = {}
        start = self.current_page * PAGE_SIZE
        for image in self.filtered[start:start + PAGE_SIZE]:
            jobs[_image_key(image)] = image
        item = self.review.itemAt(4, 1)
        if item is None and self.review.topLevelItemCount():
            item = self.review.topLevelItem(0)
        for _ in range(18):
            if item is None:
                break
            if item.parent() is not None or self.compact:
                key = item.data(0, USER_ROLE)
                if entry := self.selected.get(key):
                    jobs[key] = entry[1]
            item = self.review.itemBelow(item)
        work = {}
        for key, image in jobs.items():
            token = (self.active_kind, key)
            if token not in self.cache:
                work[token] = image
            else:
                self.cache.move_to_end(token)
                self.show_thumbnail(token, self.cache[token])
        if not work:
            return
        generation = self.thumbnail_generation

        def decode(stop):
            decoded = {}
            for token, image in work.items():
                if stop.is_set():
                    break
                decoded[token] = _preview(image)
            return decoded

        def loaded(images):
            if generation != self.thumbnail_generation:
                return
            for token, image in images.items():
                icon = QIcon(QPixmap.fromImage(image)) if not image.isNull() else QIcon()
                self.cache[token] = icon
                self.cache.move_to_end(token)
                self.show_thumbnail(token, icon)
            while len(self.cache) > 128:
                self.cache.popitem(last=False)

        self.thumbnail_stop = self.window.run_job(decode, loaded, lambda _: None)

    def show_thumbnail(self, token, icon):
        kind, key = token
        if kind != self.active_kind:
            return
        card = self.gallery.cards.get(key)
        if card is not None:
            card.setIcon(icon)
        row = self.review_items.get(key)
        if row is not None:
            row.setIcon(0, icon)

    def choose_directory(self):
        target = self.targets.get(self.active_kind)
        if self.active_kind == "legacy":
            chosen, _ = QFileDialog.getSaveFileName(self, "选择一个新的导出目录", str(target or "导出结果"))
        else:
            chosen = QFileDialog.getExistingDirectory(self, "选择导出目录", str(target or ""))
        if chosen:
            self.targets[self.active_kind] = Path(chosen)
            self.update_actions()

    def update_actions(self, *_):
        ready = not (self.loading or self.exporting)
        self.refresh.setEnabled(ready)
        self.add_batch.setEnabled(ready)
        self.save_scope.setEnabled(ready)
        self.kind.setEnabled(ready)
        self.directory.setEnabled(ready)
        self.overview.setEnabled(not self.exporting)
        self.scope.setEnabled(bool(self.batches.currentItem()))
        self.select_range.setEnabled(not self.exporting and bool(self.filtered))
        self.deselect_range.setEnabled(not self.exporting and bool(self.filtered))
        total = len(self.selected_in_scope)
        self.count.setText(f"已选 {total} 张")
        self.clear.setEnabled(not self.exporting and bool(total))
        row = self.review.currentItem()
        self.remove.setEnabled(not self.exporting and row is not None and row.parent() is not None)
        target = self.targets.get(self.active_kind)
        self.destination.setText(_short(target.name or str(target), 18) if target is not None else "尚未选择")
        self.destination.setToolTip(str(target) if target is not None else "")
        self.go.setText(f"另保存 {total} 张")
        self.go.setEnabled(ready and bool(total) and target is not None)

    def export_images(self):
        kind = self.active_kind
        target = self.targets.get(kind)
        picking = [image for _, image in self.selected_in_scope.values()]
        if self.loading or self.exporting or target is None or not picking:
            return
        thumbnails = self.overview.isChecked()
        self.exporting = True
        self.update_actions()
        self.notice.setText("正在复制所选图片…")
        self.notice.setToolTip("")

        def publish(_):
            if kind == "legacy":
                return copy_legacy_selection(picking, target, thumbnails, self.window.workspace)
            return copy_artifacts(self.window.workspace, [image.artifact_id for image in picking], target, thumbnails)

        def finish(result):
            self.exporting = False
            self.update_actions()
            if kind == "legacy" and result["copied_images"]:
                self.targets.pop(kind, None)
                self.update_actions()
            self.show_result(result, target)
            self.finish_refresh()

        def failed(reason):
            self.exporting = False
            self.update_actions()
            self.notice.setText(reason)
            self.finish_refresh()

        if self.window.run_job(publish, finish, failed) is None:
            self.exporting = False
            self.update_actions()

    def show_result(self, result, target):
        reasons = {"busy": "批次正在使用", "missing": "文件缺失", "unavailable": "文件不可用",
                   "thumbnail_unavailable": "缩略图不可用", "gallery_unavailable": "总览写入失败"}
        skipped = [*result.get("skipped", ()), *result.get("skipped_images", ()), *result.get("registration_skipped", ())]
        details = []
        for row in skipped:
            prefix = f"{Path(row['path']).name}：" if row.get("path") else ""
            details.append(prefix + reasons.get(row.get("reason"), "文件不可用或已变化"))
        details.extend(f"{name}：缩略图不可用" for name in result.get("thumbnail_errors", ()))
        summary = f"已另保存 {result['copied_images']} 张"
        if details:
            summary += f" · {len(details)} 项未完成"
            self.notice.setToolTip("\n".join(details[:30]))
        self.notice.setText(summary)
        result_box = QMessageBox(self)
        result_box.setWindowTitle("另保存结果")
        result_box.setTextFormat(Qt.TextFormat.PlainText)
        result_box.setText(summary + f"\n{target}")
        if details:
            result_box.setDetailedText("\n".join(details))
        open_result = result_box.addButton("打开保存目录", QMessageBox.ButtonRole.ActionRole)
        open_result.setEnabled(bool(result["copied_images"]))
        result_box.addButton(QMessageBox.StandardButton.Close)
        result_box.exec()
        if result_box.clickedButton() == open_result:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))


def build_export(window, page):
    splitter = getattr(page, "restore_splitter", None)
    panel = ExportPanel(window, page, compact=splitter is not None)
    if splitter is not None:
        splitter.addWidget(panel)
        splitter.setCollapsible(1, False)
        splitter.setStretchFactor(1, 0)
        splitter.setSizes([898, 288])
        page.set_result_selection = panel.set_result_selection
        history = None

        def open_history():
            nonlocal history
            if history is None:
                history = QDialog(page)
                history.setWindowTitle("历史批次 · 图片另保存")
                history.resize(920, 590)
                layout = QVBoxLayout(history)
                picker = ExportPanel(window, page)
                layout.addWidget(picker)
                history.picker = picker
            picker = history.picker
            if picker.active_kind != "legacy":
                picker.save_scope.setCurrentIndex(picker.save_scope.findData("all"))
            picker.update_catalog()
            history.open()

        page.open_save_history = open_history
    else:
        page.content.addWidget(panel, 2)
    page.set_save_batch = panel.set_save_batch
    page.refresh_save = panel.update_catalog
    previous = getattr(page, "on_enter", None)

    def on_enter():
        if previous is not None:
            previous()
        if not panel.loading:
            panel.update_catalog()

    page.on_enter = on_enter
