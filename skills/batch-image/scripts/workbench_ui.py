"""Quick Batch 的桌面窗口和后台任务入口。"""

from pathlib import Path
from threading import Event

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QButtonGroup, QFrame, QHBoxLayout, QLabel, QMainWindow, QPushButton,
    QScrollArea, QStackedWidget, QVBoxLayout, QWidget,
)


PAGES = {
    "prepare": ("批次准备", "选择原图库、编辑提示词，冻结本次候选。"),
    "submit": ("批量提交", "选择冻结批次和网关模型，设置参数后提交并查看进度。"),
    "restore": ("图片恢复与另保存", "检测和恢复回图，再把需要的图片另保存到指定目录。"),
    "resources": ("资源管理", "查看产物位置和占用，按范围清理。"),
}

STYLE = """
QWidget { color: #e7e8ef; font-size: 13px; background: #111216; }
QFrame#navigation { background: #18191e; border-right: 1px solid #292a31; }
QFrame#navigation QLabel { background: transparent; }
QLabel#brand, QLabel#section { font-size: 16px; font-weight: 700; color: #f7f7fb; }
QLabel#subtle, QLabel#breadcrumb { color: #989ba8; }
QLabel#title { font-size: 26px; font-weight: 700; }
QFrame#topbar { border-bottom: 1px solid #292a31; }
QFrame#railSeparator { background: #373942; border: 0; max-height: 1px; }
QPushButton { background: #23252c; border: 1px solid #343640; border-radius: 6px;
              padding: 7px 13px; font-weight: 500; }
QPushButton:hover { background: #2c2e37; }
QPushButton:disabled { color: #80818c; }
QPushButton#primary { background: #5e60d4; border-color: #7375e7; color: white; }
QPushButton#primary:hover { background: #6b6de1; }
QPushButton[nav="true"] { border: 1px solid #333544; background: #1d1e25;
                         color: #bfc1ce; text-align: left; padding: 10px 9px; }
QPushButton[nav="true"]:hover { background: #24252b; }
QPushButton[nav="true"]:checked { background: #2c2d47; border-color: #8386e8; color: #f0efff; }
QPushButton#resourceNavigation { background: transparent; }
QPushButton#resourceNavigation:hover { background: #24252b; }
QPushButton#resourceNavigation:checked { background: #2c2d47; }
QPushButton:focus, QComboBox:focus, QLineEdit:focus, QPlainTextEdit:focus { border-color: #7b7df1; }
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QListView, QListWidget, QTreeWidget, QTableWidget {
    background: #191b21; border: 1px solid #30323a; border-radius: 5px; padding: 5px;
    selection-background-color: #3c3e68; }
QHeaderView::section { background: #1e2027; color: #adb0bd; border: 0; padding: 7px; }
QTableView QTableCornerButton::section { background: #1e2027; border: 0px; }
QAbstractItemView { alternate-background-color: #1d1f26; }
QToolTip { color: #f0f0f5; background: #25262d; border: 1px solid #41424c; }
"""


class _WorkSignals(QObject):
    result = Signal(object)
    error = Signal(str)
    finished = Signal(object)


class _Work(QRunnable):
    def __init__(self, function):
        super().__init__()
        self.function = function
        self.stop = Event()
        self.signals = _WorkSignals()

    def run(self):
        try:
            result = self.function(self.stop)
        except Exception as exc:
            self.signals.error.emit(str(exc) or type(exc).__name__)
        else:
            self.signals.result.emit(result)
        finally:
            self.signals.finished.emit(self)


class WorkbenchPage(QWidget):
    def __init__(self, title, description, *, scrollable=False):
        super().__init__()
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(30, 24, 30, 24)
        self.body.setSpacing(14)
        label = QLabel(title)
        label.setObjectName("title")
        self.body.addWidget(label)
        description = QLabel(description)
        description.setObjectName("subtle")
        description.setWordWrap(True)
        self.body.addWidget(description)
        self.content = QVBoxLayout()
        self.content.setSpacing(10)
        if scrollable:
            host = QWidget()
            host.setLayout(self.content)
            scroll = QScrollArea()
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setWidgetResizable(True)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            scroll.setWidget(host)
            self.body.addWidget(scroll, 1)
        else:
            self.body.addLayout(self.content, 1)


class WorkbenchWindow(QMainWindow):
    def __init__(self, workspace: Path, *, page_factories=None, legacy_batches=(), smoke=False):
        super().__init__()
        self.workspace = Path(workspace)
        self.legacy_batches = tuple(legacy_batches)
        self.smoke = smoke
        self.setWindowTitle("Quick Batch · 桌面工作台")
        self.setMinimumSize(840, 600)
        self.resize(1200, 740)
        self.pool = QThreadPool(self)
        self._jobs = set()
        self._closing = False
        self.setStyleSheet(STYLE)
        host = QWidget()
        self.setCentralWidget(host)
        layout = QHBoxLayout(host)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        navigation = QFrame()
        navigation.setObjectName("navigation")
        navigation.setFixedWidth(181)
        rail = QVBoxLayout(navigation)
        rail.setContentsMargins(14, 18, 14, 14)
        rail.setSpacing(5)
        brand = QLabel("Quick Batch")
        brand.setObjectName("brand")
        brand.setContentsMargins(11, 1, 0, 16)
        rail.addWidget(brand)
        section = QLabel("工作台")
        section.setObjectName("section")
        section.setContentsMargins(11, 0, 0, 6)
        rail.addWidget(section)
        layout.addWidget(navigation)

        main = QVBoxLayout()
        main.setSpacing(0)
        layout.addLayout(main, 1)
        topbar = QFrame()
        topbar.setObjectName("topbar")
        top_layout = QHBoxLayout(topbar)
        top_layout.setContentsMargins(30, 12, 30, 12)
        self.breadcrumb = QLabel()
        self.breadcrumb.setObjectName("breadcrumb")
        top_layout.addWidget(self.breadcrumb, 1)
        main.addWidget(topbar)
        self.stack = QStackedWidget()
        main.addWidget(self.stack, 1)
        self.navigation_buttons = {}
        self.pages = {}
        self.page_group = QButtonGroup(self)
        self.page_group.setExclusive(True)
        for key, (title, description) in PAGES.items():
            button = QPushButton(f"⚙  {title}" if key == "resources" else title)
            button.setCheckable(True)
            button.setProperty("nav", True)
            button.setMinimumHeight(42)
            if key == "resources":
                rail.addStretch(1)
                separator = QFrame()
                separator.setObjectName("railSeparator")
                separator.setFixedHeight(1)
                rail.addWidget(separator)
                button.setObjectName("resourceNavigation")
                button.setAccessibleName(title)
            button.clicked.connect(lambda checked=False, name=key: self.set_page(name))
            rail.addWidget(button)
            self.page_group.addButton(button)
            self.navigation_buttons[key] = button
            page = WorkbenchPage(title, description, scrollable=key in {"submit", "restore"})
            if key in (page_factories or {}):
                page_factories[key](self, page)
            else:
                page.content.addStretch(1)
            self.pages[key] = page
            self.stack.addWidget(page)
        self.set_page("prepare")

    def set_page(self, name):
        self.stack.setCurrentWidget(self.pages[name])
        self.navigation_buttons[name].setChecked(True)
        self.current_page = name
        self.breadcrumb.setText(f"工作台  /  {PAGES[name][0]}")
        on_enter = getattr(self.pages[name], 'on_enter', None)
        if on_enter is not None and not self.smoke:
            on_enter()

    def run_job(self, function, success, failure):
        if self._closing:
            return None
        job = _Work(function)
        self._jobs.add(job)
        job.signals.result.connect(success, Qt.ConnectionType.QueuedConnection)
        job.signals.error.connect(failure, Qt.ConnectionType.QueuedConnection)
        job.signals.finished.connect(self._job_done, Qt.ConnectionType.QueuedConnection)
        self.pool.start(job)
        return job.stop

    @Slot(object)
    def _job_done(self, job):
        self._jobs.discard(job)
        if self._closing and not self._jobs:
            self.close()

    def closeEvent(self, event):
        self._closing = True
        for job in self._jobs:
            job.stop.set()
        if self._jobs:
            self.breadcrumb.setText("正在停止派发并等待后台任务收尾…")
            self.centralWidget().setEnabled(False)
            event.ignore()
        else:
            event.accept()
