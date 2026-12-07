"""完整版工作台的版本信息和只读更新检查。"""

from datetime import datetime
from pathlib import Path
import sys

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFormLayout, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QWidget

from batch_image.desktop_version import get_desktop_version
from batch_image.workbench_update import check_update


def _value(text):
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setWordWrap(True)
    label.setText(text)
    return label


class UpdatePanel(QWidget):
    def __init__(self, window, page):
        super().__init__(page)
        self.window = window
        self.release = None
        try:
            self.version = get_desktop_version()
        except (OSError, ValueError, KeyError, TypeError):
            self.version = None
        layout = QFormLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setVerticalSpacing(12)
        layout.addRow("当前版本", _value(f"v{self.version}" if self.version else "无法读取"))
        location = Path(sys.executable) if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
        layout.addRow("程序位置", _value(str(location)))
        layout.addRow("工作区", _value(str(window.workspace.absolute())))
        self.latest = _value("尚未检查")
        self.checked_at = _value("尚未检查")
        self.status = _value("")
        layout.addRow("可用版本", self.latest)
        layout.addRow("上次检查", self.checked_at)

        self.check = QPushButton("获取更新")
        self.check.setObjectName("primary")
        self.check.setEnabled(self.version is not None)
        self.check.clicked.connect(self._check)
        self.open_release = QPushButton("打开 GitHub 发布页")
        self.open_release.setEnabled(False)
        self.open_release.clicked.connect(self._open_release)
        actions = QHBoxLayout()
        actions.addWidget(self.check)
        actions.addWidget(self.open_release)
        actions.addStretch()
        layout.addRow(actions)
        layout.addRow(self.status)

        self.notes = QPlainTextEdit()
        self.notes.setReadOnly(True)
        self.notes.setMinimumHeight(100)
        self.notes.setMaximumHeight(180)
        self.notes.setPlaceholderText("暂无发布说明")
        layout.addRow("发布说明", self.notes)
        if self.version is None:
            self.status.setText("缺少构建版本信息，无法检查更新")

    def _check(self):
        self.check.setEnabled(False)
        self.release = None
        self.open_release.setEnabled(False)
        self.latest.setText("检查中")
        self.notes.clear()
        self.status.setText("正在检查 GitHub 正式版本…")
        job = self.window.run_job(
            lambda stop: check_update(self.version, stop_event=stop), self._checked, self._failed)
        if job is None:
            self._failed("工作台正在关闭")

    def _checked(self, release):
        self.check.setEnabled(True)
        self.checked_at.setText(datetime.now().strftime("%Y-%m-%d %H:%M"))
        self.release = release
        if release is None:
            self.latest.setText(f"v{self.version}")
            self.status.setText("当前已是最新版本")
        else:
            self.latest.setText(release.tag)
            self.status.setText(f"发现新版本，发布日期：{release.published_at[:10]}")
            self.notes.setPlainText(release.notes)
            self.open_release.setEnabled(True)

    def _failed(self, message):
        self.check.setEnabled(True)
        self.checked_at.setText(datetime.now().strftime("%Y-%m-%d %H:%M"))
        self.latest.setText("未确认")
        self.status.setText(message)

    def _open_release(self):
        if self.release and not QDesktopServices.openUrl(QUrl(self.release.page_url)):
            self.status.setText("无法打开默认浏览器")


def build_settings(window, page):
    page.settings = UpdatePanel(window, page)
    page.content.addWidget(page.settings)
    page.content.addStretch()
