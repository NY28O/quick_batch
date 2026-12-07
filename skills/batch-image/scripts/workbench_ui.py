"""Quick Batch 的桌面窗口和后台任务入口。"""

from pathlib import Path
from threading import Event

from PySide6.QtCore import QByteArray, QObject, QRunnable, QSize, QThreadPool, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QFrame, QHBoxLayout, QLabel, QMainWindow, QPushButton,
    QScrollArea, QStackedWidget, QVBoxLayout, QWidget,
)


PAGES = {
    "prepare": ("批次准备", "在同一批次组织不同类型的任务，统一检查后冻结候选。"),
    "submit": ("批量提交", "选择任务并核对请求数，确认后再发送至网关。"),
    "restore": ("图片恢复与另保存", "查看有效回图、补齐缺口，再把所需图片保存到本地目录。"),
    "resources": ("资源管理", "查看已登记产物的位置与占用，按批次、类型或勾选范围清理。"),
    "settings": ("设置与更新", ""),
}

NAV_ICONS = {
    "settings": '<path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.38a2 2 0 0 0-.73-2.73l-.15-.1a2 2 0 0 1-1-1.72v-.51a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"/><circle cx="12" cy="12" r="3"/>',
    "prepare": '<rect x="3" y="5" width="18" height="15" rx="2"/><path d="M3 10h18m-11 4h6m-6 3h4M8 3v4m8-4v4"/>',
    "submit": '<path d="m21 3-6.4 18-3.9-8.9L2 8.6 21 3zM21 3 10.7 12.1"/>',
    "restore": '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="m3 17 5-5 5 5 3-3 5 5"/><circle cx="15" cy="8" r="1.1"/>',
    "resources": '<path d="M3 7h7l2 2h9v10a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V7zM3 7V5a1 1 0 0 1 1-1h5l2 2h8a2 2 0 0 1 2 2v1M8 15h8"/>',
}

STYLE = """
QWidget { color: #f1f1f5; font-family: "Microsoft YaHei UI"; font-size: 13px; }
QMainWindow, QWidget#centralHost { background: #111216; }
QDialog, QMenu { background: #181a21; }
QMenu::item:selected { background: #292744; }
QFrame#navigation { background: #171920; border-right: 1px solid #2a2d38; }
QFrame#navigation QLabel { background: transparent; }
QLabel#brand { font-family: "Segoe UI"; font-size: 17px; font-weight: 700; color: #f0eefc; }
QLabel#section, QLabel#brandCaption { font-size: 11px; color: #9399ab; }
QLabel#subtle, QLabel#breadcrumb, QLabel#muted { color: #a0a6b7; }
QLabel#title { font-size: 28px; font-weight: 700; }
QLabel#sectionTitle { font-size: 15px; font-weight: 650; }
QFrame#panel, QWidget#panel { background: #181a21; border: 1px solid #2a2d38; border-radius: 8px; }
QFrame#footerPanel, QWidget#footerPanel { background: #15171e; border: 1px solid #2a2d38; border-radius: 8px; }
QFrame#topbar { background: #181a21; border-bottom: 1px solid #2a2d38; }
QFrame#railSeparator { background: #2a2d38; border: 0; max-height: 1px; }
QPushButton { background: #22242e; border: 1px solid #373b4a; border-radius: 6px;
              padding: 7px 13px; font-weight: 500; }
QPushButton:hover { background: #2c2e37; }
QPushButton:disabled, QPushButton#primary:disabled { color: #858a9b; background: #20222b; border-color: #303343; }
QPushButton#primary:enabled { background: #6259d7; border-color: #8c80ee; color: white; font-weight: 650; }
QPushButton#primary:hover:enabled { background: #6e65e2; }
QPushButton[nav="true"] { border: 1px solid transparent; background: transparent;
                         color: #aeb3c4; font-size: 12px; text-align: left; padding: 8px 9px; }
QPushButton[nav="true"]:hover { background: #242533; }
QPushButton[nav="true"]:checked { background: #292744; border-color: #45406d; color: #eeebff; font-weight: 650; }
QPushButton:focus, QComboBox:focus, QLineEdit:focus, QPlainTextEdit:focus { border-color: #9589f7; }
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QListView, QListWidget, QTreeWidget, QTableWidget {
    background: #191b23; border: 1px solid #2f3240; border-radius: 5px; padding: 5px;
    selection-color: #f1f1f5; selection-background-color: #282641; }
QHeaderView { background: #20222d; }
QHeaderView::section { background: #20222d; color: #b8bdcd; border: 0; padding: 7px; }
QTableView QTableCornerButton::section { background: #20222d; border: 0; }
QAbstractItemView { alternate-background-color: #1c1e28; }
QTableView { gridline-color: #2a2d38; }
QProgressBar { border: 1px solid #2f3240; background: #1c1e28; border-radius: 4px; text-align: center; }
QProgressBar::chunk { background: #7669e5; border-radius: 3px; }
QSplitter::handle { background: #2a2d38; }
QSplitter::handle:horizontal { margin-left: 5px; margin-right: 5px; }
QSplitter::handle:vertical { margin-top: 5px; margin-bottom: 5px; }
QSplitter::handle:hover { background: #9589f7; }
QScrollBar:vertical { width: 10px; background: #15171e; }
QScrollBar:horizontal { height: 10px; background: #15171e; }
QScrollBar::handle { background: #484c60; border: 2px solid #15171e; border-radius: 4px; min-height: 20px; min-width: 20px; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QToolTip { color: #f0f0f5; background: #25262d; border: 1px solid #41424c; }
"""


def navigation_icon(name):
    icon = QIcon()
    for state, color in ((QIcon.State.Off, "#8d93af"), (QIcon.State.On, "#b3a9ff")):
        source = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
                  f'stroke="{color}" stroke-width="1.6" stroke-linecap="round" '
                  f'stroke-linejoin="round">{NAV_ICONS[name]}</svg>')
        renderer = QSvgRenderer(QByteArray(source.encode()))
        for scale in (1, 2):
            pixmap = QPixmap(16 * scale, 16 * scale)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            renderer.render(painter)
            painter.end()
            pixmap.setDevicePixelRatio(scale)
            icon.addPixmap(pixmap, QIcon.Mode.Normal, state)
    return icon


class NavigationButton(QPushButton):
    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isChecked():
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#9f94ff"))
            painter.drawRoundedRect(0, (self.height() - 17) // 2, 3, 17, 1.5, 1.5)
            painter.end()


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
        self.body.setContentsMargins(24, 19, 24, 16)
        self.body.setSpacing(17)
        heading = QHBoxLayout()
        heading.setSpacing(12)
        heading_text = QVBoxLayout()
        heading_text.setSpacing(4)
        label = QLabel(title)
        label.setObjectName("title")
        heading_text.addWidget(label)
        if description:
            subtitle = QLabel(description)
            subtitle.setObjectName("subtle")
            subtitle.setWordWrap(True)
            heading_text.addWidget(subtitle)
        heading.addLayout(heading_text, 1)
        self.heading_actions = QHBoxLayout()
        self.heading_actions.setSpacing(8)
        heading.addLayout(self.heading_actions, 0)
        self.body.addLayout(heading)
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
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen is not None else None
        self.resize(
            min(1440, available.width() - 32) if available else 1440,
            min(758, available.height() - 64) if available else 758,
        )
        self.pool = QThreadPool(self)
        self._jobs = set()
        self._closing = False
        self.current_page = None
        self._navigation_id = 0
        self.setStyleSheet(STYLE)
        host = QWidget()
        host.setObjectName("centralHost")
        self.setCentralWidget(host)
        layout = QHBoxLayout(host)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        navigation = QFrame()
        navigation.setObjectName("navigation")
        navigation.setFixedWidth(192)
        rail = QVBoxLayout(navigation)
        rail.setContentsMargins(13, 22, 13, 15)
        rail.setSpacing(4)
        brand = QLabel("Quick Batch")
        brand.setObjectName("brand")
        brand.setContentsMargins(0, 0, 0, 0)
        brand_caption = QLabel("图像批处理工作台")
        brand_caption.setObjectName("brandCaption")
        brand_layout = QVBoxLayout()
        brand_layout.setSpacing(3)
        brand_layout.setContentsMargins(10, 0, 0, 0)
        brand_layout.addWidget(brand)
        brand_layout.addWidget(brand_caption)
        rail.addLayout(brand_layout)
        rail.addSpacing(20)
        section = QLabel("批次工作流")
        section.setObjectName("section")
        section.setContentsMargins(10, 0, 0, 5)
        rail.addWidget(section)
        layout.addWidget(navigation)

        main = QVBoxLayout()
        main.setSpacing(0)
        layout.addLayout(main, 1)
        topbar = QFrame()
        topbar.setObjectName("topbar")
        top_layout = QHBoxLayout(topbar)
        top_layout.setContentsMargins(24, 7, 24, 7)
        self.breadcrumb = QLabel()
        self.breadcrumb.setObjectName("breadcrumb")
        top_layout.addWidget(self.breadcrumb, 1)
        main.addWidget(topbar)
        topbar.hide()
        self._status_bar = topbar
        self.stack = QStackedWidget()
        main.addWidget(self.stack, 1)
        self.navigation_buttons = {}
        self.pages = {}
        self.page_group = QButtonGroup(self)
        self.page_group.setExclusive(True)
        for key, (title, description) in PAGES.items():
            button = NavigationButton(title)
            button.setIcon(navigation_icon(key))
            button.setIconSize(QSize(16, 16))
            button.setCheckable(True)
            button.setProperty("nav", True)
            button.setFixedHeight(40)
            if key == "resources":
                rail.addStretch(1)
                separator = QFrame()
                separator.setObjectName("railSeparator")
                separator.setFixedHeight(1)
                rail.addWidget(separator)
                rail.addSpacing(5)
                button.setObjectName("resourceNavigation")
                button.setAccessibleName(title)
            button.clicked.connect(lambda checked=False, name=key: self.set_page(name))
            rail.addWidget(button)
            self.page_group.addButton(button)
            self.navigation_buttons[key] = button
            page = WorkbenchPage(title, description, scrollable=key == "submit")
            if key in (page_factories or {}):
                page_factories[key](self, page)
            else:
                page.content.addStretch(1)
            self.pages[key] = page
            self.stack.addWidget(page)
        self.set_page("prepare")

    def set_page(self, name):
        previous = self.current_page
        target = self.pages[name]
        self.current_page = name
        self.stack.setCurrentWidget(target)
        self.navigation_buttons[name].setChecked(True)
        self.breadcrumb.setText(f"工作台  /  {PAGES[name][0]}")
        self._navigation_id += 1
        if self.smoke:
            return
        navigation_id = self._navigation_id
        if previous is not None and previous != name:
            on_leave = getattr(self.pages[previous], "on_leave", None)
            if on_leave is not None:
                on_leave()
        on_enter = getattr(target, "on_enter", None)
        if on_enter is not None:
            def enter_current():
                if not self._closing and self._navigation_id == navigation_id:
                    on_enter()
            QTimer.singleShot(0, self, enter_current)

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
            self._status_bar.show()
            self.centralWidget().setEnabled(False)
            event.ignore()
        else:
            event.accept()
