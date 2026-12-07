"""Quick Batch 桌面工作台入口。"""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from PySide6.QtCore import QStandardPaths
from PySide6.QtWidgets import QApplication

from batch_image.desktop_version import get_desktop_version
from workbench_ui import PAGES, WorkbenchWindow
from workbench_export import build_export
from workbench_prepare import build_prepare
from workbench_resource_ui import build_resources
from workbench_restore import build_restore
from workbench_settings import build_settings
from workbench_submit import build_submit


def _workspace():
    return Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation))


def _application():
    app = QApplication.instance() or QApplication([])
    app.setApplicationName("Quick Batch")
    return app


def page_factories():
    return {"prepare": build_prepare, "submit": build_submit, "restore": build_restore_save,
            "resources": build_resources, "settings": build_settings}


def build_restore_save(window, page):
    build_restore(window, page)
    build_export(window, page)


def smoke_test(report=None, workspace=None):
    if workspace is None:
        with TemporaryDirectory() as scratch:
            return smoke_test(report, Path(scratch))
    app = _application()
    window = WorkbenchWindow(workspace, page_factories=page_factories(), smoke=True)
    try:
        window.show()
        visited = []
        for key in PAGES:
            window.navigation_buttons[key].click()
            app.processEvents()
            if window.stack.currentWidget() != window.pages[key] or window.current_page != key:
                raise RuntimeError(f"无法打开工作台功能：{key}")
            visited.append(key)
        if report is not None:
            report.write_text(json.dumps({"platform": app.platformName(), "pages": visited,
                                          "version": get_desktop_version()}), encoding="utf-8")
    finally:
        window.close()
    return 0


def launch(argv=None, *, legacy_batches=(), initial_page="prepare"):
    parser = argparse.ArgumentParser(description="Quick Batch 桌面工作台")
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--smoke-test", action="store_true")
    parser.add_argument("--smoke-report", type=Path)
    args = parser.parse_args(argv)
    if args.smoke_test:
        return smoke_test(args.smoke_report, args.workspace)
    app = _application()
    window = WorkbenchWindow(args.workspace or _workspace(), page_factories=page_factories(),
                             legacy_batches=legacy_batches)
    target_page = "restore" if initial_page == "export" else initial_page
    if target_page != window.current_page:
        window.set_page(target_page)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(launch())
