import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))

from batch_image.workbench_update import check_update


def release(tag, *, draft=False, prerelease=False, complete=True):
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease,
            "published_at": "2026-12-07T00:00:00Z", "body": "Release notes",
            "html_url": "https://not-the-release.example/",
            "assets": [{"name": "BatchImageExport.exe", "state": "uploaded"}]
            + ([{"name": "SHA256SUMS.txt", "state": "uploaded"}] if complete else [])}


class ReleaseCheckTests(unittest.TestCase):
    def test_chooses_highest_stable_desktop_release_and_uses_known_origin(self):
        rows = [release("v0.9.9"), release("v0.10.0"), release("v2.0.0", draft=True),
                release("v3.0.0", prerelease=True), release("quick-batch-lite-v9.0.0")]
        with patch("batch_image.workbench_update._open", return_value=io.BytesIO(json.dumps(rows).encode())) as opener:
            result = check_update("0.7.2")
        self.assertEqual(result.tag, "v0.10.0")
        self.assertEqual(result.page_url, "https://github.com/NY28O/quick_batch/releases/tag/v0.10.0")
        self.assertEqual(opener.call_args.args[0].host, "api.github.com")
        self.assertIsNone(opener.call_args.args[0].get_header("Authorization"))

    def test_equal_version_is_not_an_update(self):
        payload = json.dumps([release("v0.7.2")]).encode()
        with patch("batch_image.workbench_update._open", return_value=io.BytesIO(payload)):
            self.assertIsNone(check_update("0.7.2"))

    def test_incomplete_top_release_does_not_fall_back(self):
        rows = [release("v0.10.0", complete=False), release("v0.9.9")]
        with patch("batch_image.workbench_update._open", return_value=io.BytesIO(json.dumps(rows).encode())):
            with self.assertRaisesRegex(ValueError, "附件不完整"):
                check_update("0.7.2")

    def test_network_error_is_not_treated_as_no_update(self):
        with patch("batch_image.workbench_update._open", side_effect=URLError("offline")):
            with self.assertRaisesRegex(ValueError, "GitHub"):
                check_update("0.7.2")
