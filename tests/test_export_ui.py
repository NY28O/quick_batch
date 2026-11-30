import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "batch-image" / "scripts"
sys.path.insert(0, str(SCRIPTS))

try:
    import tkinter
except ImportError:
    tkinter = None


@unittest.skipIf(tkinter is None, "Tkinter is not installed")
class ExportUiLocationTests(unittest.TestCase):
    def setUp(self):
        from batch_image import export_ui
        self.export_ui = export_ui
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        self.elsewhere = self.workspace / "unrelated"
        self.elsewhere.mkdir()
        (self.elsewhere / "runs").mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.elsewhere)

    def test_source_uses_project_runs_when_started_elsewhere(self):
        project = self.workspace / "source"
        module = project / "skills" / "batch-image" / "scripts" / "batch_image" / "export_ui.py"
        runs = project / "runs"
        runs.mkdir(parents=True)
        with patch.object(self.export_ui, "__file__", str(module)):
            self.assertEqual(self.export_ui.batch_runs_dir(), runs)

    def test_exe_uses_adjacent_runs_even_when_runs_does_not_exist(self):
        app = self.workspace / "portable"
        app.mkdir()
        fake_exe = app / "打开图形导出工具.exe"
        unpack = self.workspace / "_MEI12345"
        unpack.mkdir()
        (unpack / "runs").mkdir()
        with patch.object(sys, "frozen", True, create=True), \
             patch.object(sys, "executable", str(fake_exe)), \
             patch.object(sys, "_MEIPASS", str(unpack), create=True):
            self.assertEqual(self.export_ui.batch_runs_dir(), app / "runs")
            (app / "runs").mkdir()
            self.assertEqual(self.export_ui.batch_runs_dir(), app / "runs")
