import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'skills/batch-image/scripts'))

from batch_image.desktop_version import parse_release_tag, get_desktop_version


class DesktopVersionTests(unittest.TestCase):
    def test_parse_release_tag_uses_numeric_triplet(self):
        self.assertEqual(parse_release_tag('v0.10.0'), (0, 10, 0))
        self.assertGreater(parse_release_tag('v0.10.0'), parse_release_tag('v0.9.9'))

    def test_parse_release_tag_rejects_non_release_tags(self):
        for tag in ('0.7.2', 'v1.2', 'v1.2.3-rc1', 'latest', 'v1.2.3+build'):
            with self.assertRaises(ValueError):
                parse_release_tag(tag)

    def test_get_desktop_version_reads_plugin_metadata(self):
        expected = json.loads((ROOT / '.codex-plugin/plugin.json').read_text(encoding='utf-8'))['version']
        self.assertEqual(get_desktop_version(), expected)

    def test_version_reads_bundled_metadata_without_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / 'plugin.json').write_text('{"version":"1.2.3"}', encoding='utf-8')
            with patch.object(sys, '_MEIPASS', directory, create=True):
                self.assertEqual(get_desktop_version(), '1.2.3')
