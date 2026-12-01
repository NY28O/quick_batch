"""在新窗口中选择并导出已有 Quick Batch 批次。"""

from pathlib import Path
from dataclasses import dataclass
import sys
from types import SimpleNamespace

from PySide6.QtCore import QSize, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QImageReader, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
    QTreeWidget, QTreeWidgetItem,
)

from batch_image.catalog import BatchEntry, discover_batches
from batch_image.export import export_results
from batch_image.workbench_resources import copy_artifacts, export_legacy_with_registration, list_resources


@dataclass(frozen=True)
class DesktopImage:
    artifact_id: str
    task_id: str
    source: Path
    state: str
    note: str = ""


def open_desktop_batches(workspace, kind):
    resources = list_resources(workspace, verify_content=False)
    by_run = {}
    # 导出列表读取登记，不要求原始身份仍匹配；导出不受技术结论约束。
    for row in resources["items"]:
        if row["kind"] != kind or row["status"] not in ("present", "replaced"):
            continue
        run = row["source"]["run_id"]
        folder = Path(row["batch"])
        by_run.setdefault((folder, run), []).append(DesktopImage(
            row["id"], row["source"]["task_id"], Path(row["path"]), row["status"],
            "文件已变动" if row["status"] == "replaced" else "可导出",
        ))
    batches = tuple(BatchEntry(folder, f"{folder.name} · {run[:8]}", 0, tuple(images))
                    for (folder, run), images in reversed(tuple(by_run.items())))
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


def build_export(window, page):
    root = _default_runs()
    extra = list(getattr(window, 'legacy_batches', ()))
    selected = {}
    rows = []
    tools = QHBoxLayout()
    kind = QComboBox()
    kind.addItem("模型原始返回", "raw")
    kind.addItem("恢复稿", "restore")
    kind.addItem("旧批次", "legacy")
    tools.addWidget(kind)
    add_batch = QPushButton("添加旧批次…")
    refresh = QPushButton("刷新")
    search = QLineEdit()
    search.setPlaceholderText("筛选任务编号或批次名称")
    tools.addWidget(add_batch)
    tools.addWidget(refresh)
    tools.addWidget(search, 1)
    page.content.addLayout(tools)
    body = QHBoxLayout()
    tree = QTreeWidget()
    tree.setHeaderLabels(("批次 / 任务", "图片", "状态"))
    tree.setAlternatingRowColors(True)
    tree.setColumnWidth(0, 250)
    body.addWidget(tree, 1)
    image_label = QLabel("选中一行查看预览")
    image_label.setMinimumWidth(220)
    image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    body.addWidget(image_label)
    page.content.addLayout(body, 1)
    footer = QHBoxLayout()
    count = QLabel("未选中图片")
    count.setObjectName("subtle")
    clear = QPushButton("清空已选")
    thumbnails = QCheckBox("生成缩略图总览")
    thumbnails.setChecked(True)
    copy = QPushButton("导出所选…")
    copy.setObjectName("primary")
    copy.setEnabled(False)
    footer.addWidget(count, 1)
    footer.addWidget(clear)
    footer.addWidget(thumbnails)
    footer.addWidget(copy)
    page.content.addLayout(footer)
    notice = QLabel("按产物类型浏览批次，可以跨批次勾选导出。")
    notice.setTextFormat(Qt.TextFormat.PlainText)
    notice.setWordWrap(True)
    notice.setObjectName("subtle")
    page.content.addWidget(notice)
    exporting = False

    def update_count():
        count.setText(f"已选 {len(selected)} 张")
        copy.setEnabled(bool(selected) and not exporting)

    def sync_count(item, column):
        image = item.data(0, Qt.ItemDataRole.UserRole)
        if image is not None:
            if item.checkState(0) == Qt.CheckState.Checked:
                selected[image] = None
            else:
                selected.pop(image, None)
            update_count()

    def render():
        words = search.text().casefold().strip()
        tree.blockSignals(True)
        try:
            tree.clear()
            for entry in rows:
                visible = [image for image in entry.images if not words or words in entry.name.casefold()
                           or words in image.task_id.casefold()]
                if not visible:
                    continue
                parent = QTreeWidgetItem(tree, [f"{entry.name}  ·  {len(visible)} 张"])
                parent.setToolTip(0, str(entry.path))
                parent.setFlags(parent.flags() | Qt.ItemFlag.ItemIsAutoTristate | Qt.ItemFlag.ItemIsUserCheckable)
                parent.setCheckState(0, Qt.CheckState.Unchecked)
                for image in visible:
                    status = image.note if isinstance(image, DesktopImage) else (
                        "可导出" if image.state == "done" else "待核查")
                    item = QTreeWidgetItem(parent, [image.task_id, image.source.name, status])
                    item.setData(0, Qt.ItemDataRole.UserRole, image)
                    item.setCheckState(0, Qt.CheckState.Checked if image in selected else Qt.CheckState.Unchecked)
                if tree.topLevelItemCount() == 1:
                    parent.setExpanded(True)
        finally:
            tree.blockSignals(False)
        update_count()

    def loaded(catalog):
        nonlocal rows
        refresh.setEnabled(True)
        kind.setEnabled(True)
        add_batch.setEnabled(kind.currentData() == "legacy")
        rows = catalog.batches
        available = {image for entry in rows for image in entry.images}
        for image in list(selected):
            if image not in available:
                del selected[image]
        suffix = f"，跳过 {catalog.skipped} 项" if catalog.skipped else ""
        if not rows and kind.currentData() == "legacy":
            suffix += "。可把已有批次放入 runs，或通过「添加旧批次」打开。"
        notice.setText(f"已找到 {len(rows)} 个批次" + suffix)
        render()

    def update():
        notice.setText("正在读取批次…")
        refresh.setEnabled(False)
        add_batch.setEnabled(False)
        current_kind = kind.currentData()
        kind.setEnabled(False)
        batch_dirs = tuple(extra)

        def failed(reason):
            add_batch.setEnabled(current_kind == "legacy")
            refresh.setEnabled(True)
            kind.setEnabled(True)
            notice.setText(reason)

        def load(_):
            if current_kind == "legacy":
                return open_legacy_batches(root, batch_dirs)
            return open_desktop_batches(window.workspace, current_kind)

        window.run_job(load, loaded, failed)

    def pick_batch():
        name = QFileDialog.getExistingDirectory(page, "选择含有 snapshot.json 的旧批次目录")
        if name:
            path = Path(name)
            if path not in extra:
                extra.append(path)
            update()

    def preview(item, _):
        image = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        if image is None:
            image_label.setText("选中一行查看预览")
            return
        reader = QImageReader(str(image.source))
        reader.setScaledSize(reader.size().scaled(QSize(220, 260), Qt.AspectRatioMode.KeepAspectRatio))
        bitmap = reader.read()
        if bitmap.isNull():
            image_label.setText("无法读取图片预览")
        else:
            image_label.setPixmap(QPixmap.fromImage(bitmap))

    def export():
        nonlocal exporting
        picking = list(selected)
        if not picking or exporting:
            return
        is_legacy = kind.currentData() == "legacy"
        if is_legacy:
            chosen, _ = QFileDialog.getSaveFileName(page, "选择一个新的导出目录", "导出结果")
        else:
            chosen = QFileDialog.getExistingDirectory(page, "选择导出目录")
        if not chosen:
            return
        target = Path(chosen)
        wants_thumbs = thumbnails.isChecked()
        exporting = True
        kind.setEnabled(False)
        update_count()
        notice.setText("正在复制所选图片…")
        notice.setToolTip("")

        def finish(result):
            nonlocal exporting
            exporting = False
            kind.setEnabled(True)
            update_count()
            reasons = {"busy": "批次正在使用", "missing": "文件缺失", "unavailable": "文件不可用",
                       "thumbnail_unavailable": "缩略图不可用", "gallery_unavailable": "总览写入失败"}
            skipped = [*result.get('skipped', ()), *result.get('skipped_images', ()),
                       *result.get('registration_skipped', ())]
            labels = [f"{Path(row['path']).name}：" if row.get('path') else "" for row in skipped]
            details = [label + reasons.get(row.get('reason'), '文件不可用或已变化')
                       for label, row in zip(labels, skipped)]
            details.extend(f"{name}：缩略图不可用" for name in result.get('thumbnail_errors', ()))
            summary = f"已导出 {result['copied_images']} 张 · {target}"
            if details:
                summary += f" · {len(details)} 项未完成（见详情）"
                notice.setToolTip("\n".join(details[:30]))
            notice.setText(summary)
            if result['copied_images']:
                result_box = QMessageBox(page)
                result_box.setWindowTitle("导出结果")
                result_box.setTextFormat(Qt.TextFormat.PlainText)
                result_box.setText(summary)
                if details:
                    result_box.setDetailedText("\n".join(details))
                open_result = result_box.addButton("打开导出目录", QMessageBox.ButtonRole.ActionRole)
                result_box.addButton(QMessageBox.StandardButton.Close)
                result_box.exec()
                if result_box.clickedButton() == open_result:
                    QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

        def fail(reason):
            nonlocal exporting
            exporting = False
            kind.setEnabled(True)
            update_count()
            notice.setText(reason)

        def publish(_):
            if is_legacy:
                return copy_legacy_selection(picking, target, wants_thumbs, window.workspace)
            return copy_artifacts(window.workspace, [image.artifact_id for image in picking], target, wants_thumbs)

        window.run_job(publish, finish, fail)

    def clear_selection():
        selected.clear()
        render()

    add_batch.clicked.connect(pick_batch)
    refresh.clicked.connect(update)
    def select_kind():
        nonlocal rows
        rows = []
        clear_selection()
        update()

    if extra:
        kind.setCurrentIndex(kind.findData("legacy"))
    add_batch.setEnabled(kind.currentData() == "legacy")
    kind.currentIndexChanged.connect(select_kind)
    search.textChanged.connect(render)
    clear.clicked.connect(clear_selection)
    tree.itemChanged.connect(sync_count)
    tree.currentItemChanged.connect(preview)
    copy.clicked.connect(export)
    page.on_enter = lambda: update() if refresh.isEnabled() else None
