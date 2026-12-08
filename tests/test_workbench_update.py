import http.client
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/batch-image/scripts"))

from batch_image import workbench_update as updater

MANIFEST_URL = "https://github.com/NY28O/quick_batch/releases/latest/download/latest.json"


def manifest(**fields):
    return {"schema": 1, "channel": "quick-batch-windows-x64", "tag": "v0.10.0",
            "notes": "发布说明", "assets": ["BatchImageExport.exe", "SHA256SUMS.txt"],
            "sha256": "a" * 64, **fields}


def response(**fields):
    return io.BytesIO(json.dumps(manifest(**fields)).encode())


class ReleaseCheckTests(unittest.TestCase):
    def test_reads_only_the_public_manifest(self):
        with patch.object(updater, "_open", return_value=response()) as opener:
            try:
                result = updater.check_update("0.9.9")
            except ValueError as exc:
                self.fail(f"正式清单应可用：{exc}")
        request = opener.call_args.args[0]
        self.assertEqual(request.full_url, MANIFEST_URL)
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(result.tag, "v0.10.0")
        self.assertEqual(result.notes, "发布说明")
        self.assertTrue(result.is_newer_than("0.9.9"))
        self.assertFalse(result.is_newer_than("0.10.0"))
        self.assertFalse(result.is_newer_than("0.10.1"))
        self.assertEqual(result.page_url, "https://github.com/NY28O/quick_batch/releases/tag/v0.10.0")
        self.assertEqual(opener.call_count, 1)

    def test_rejects_incomplete_or_wrong_channel_manifests(self):
        payloads = [
            (response(assets=["BatchImageExport.exe"]), "附件"),
            (response(channel="quick-batch-lite"), "渠道"),
            (response(tag="v0.10.0-rc.1"), "版本"),
            (response(sha256="invalid"), "SHA-256"),
            (response(schema=True), "格式"),
            (response(notes="\ud800"), "发布说明"),
            (io.BytesIO(b"<html>gateway</html>"), "格式"),
        ]
        for payload, message in payloads:
            with self.subTest(message=message), patch.object(updater, "_open", return_value=payload):
                with self.assertRaisesRegex(ValueError, message):
                    updater.check_update("0.9.9")

    def test_limits_the_response_size(self):
        with patch.object(updater, "_open", return_value=io.BytesIO(b" " * (128 * 1024 + 1))):
            with self.assertRaisesRegex(ValueError, "过大"):
                updater.check_update("0.9.9")

    def test_rejects_manifest_copied_to_the_wrong_release(self):
        payload = response()
        payload.release_tag = "v0.10.1"
        with patch.object(updater, "_open", return_value=payload):
            with self.assertRaisesRegex(ValueError, "不一致"):
                updater.check_update("0.9.9")

    def test_cache_round_trips_long_unicode_notes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "update-check.json"
            checked_at = datetime(2026, 12, 8, tzinfo=timezone.utc)
            saved = updater.ReleaseInfo("v0.10.0", "\U0001f4e6" * 20000, "a" * 64)
            updater.save_last_check(path, saved, checked_at)
            self.assertEqual(updater.load_last_check(path), (saved, checked_at))

    def test_transient_read_failure_retries_once(self):
        class BrokenResponse(io.BytesIO):
            def read(self, size):
                raise http.client.IncompleteRead(b"")

        with patch.object(updater, "_open", side_effect=[BrokenResponse(), response()]) as opener:
            try:
                result = updater.check_update("0.9.9")
            except ValueError as exc:
                self.fail(f"暂时中断后应可重试：{exc}")
        self.assertEqual(result.tag, "v0.10.0")
        self.assertEqual(opener.call_count, 2)

    def test_offline_is_an_error_after_two_attempts(self):
        with patch.object(updater, "_open", side_effect=URLError("offline")) as opener:
            with self.assertRaisesRegex(ValueError, "无法连接"):
                updater.check_update("0.9.9")
        self.assertEqual(opener.call_count, 2)

    def test_missing_manifest_and_rate_limits_are_not_retried(self):
        for status, message in [(404, "未提供更新清单"), (429, "429"), (403, "403")]:
            with self.subTest(status=status), patch.object(
                updater, "_open", side_effect=HTTPError(MANIFEST_URL, status, "denied", {}, None)
            ) as opener:
                with self.assertRaisesRegex(ValueError, message):
                    updater.check_update("0.9.9")
                self.assertEqual(opener.call_count, 1)

    def test_redirect_keeps_the_official_repository_and_asset_host(self):
        handler = getattr(updater, "_ReleaseRedirect", None)
        self.assertIsNotNone(handler)
        request = Request(MANIFEST_URL)
        official = "https://github.com/NY28O/quick_batch/releases/download/v0.10.0/latest.json"
        cdn = "https://release-assets.githubusercontent.com/github-production-release-asset/id?signature=example"
        self.assertEqual(handler().redirect_request(request, None, 302, "", {}, official).full_url, official)
        self.assertEqual(handler().redirect_request(Request(official), None, 302, "", {}, cdn).full_url, cdn)
        for bad in (official.replace("https:", "http:"), official.replace("NY28O", "other"),
                    official.replace("v0.10.0", "quick-batch-lite-v0.10.0"),
                    official.replace("github.com", "github.com.attacker.invalid")):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "跳转"):
                    handler().redirect_request(request, None, 302, "", {}, bad)

    def test_release_asset_generator_matches_the_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            dist = Path(directory)
            (dist / "BatchImageExport.exe").write_bytes(b"abc")
            notes = dist / "notes.txt"
            notes.write_text("发布说明\n\n修复更新检查。\n", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "-B", str(ROOT / "scripts/build-update-assets.py"), str(dist), str(notes)],
                capture_output=True, cwd=ROOT,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            metadata = json.loads((ROOT / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
            asset = json.loads((dist / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(asset["tag"], "v" + metadata["version"])
            self.assertEqual(asset["channel"], "quick-batch-windows-x64")
            self.assertEqual(asset["notes"], "发布说明\n\n修复更新检查。")
            self.assertEqual(asset["sha256"], "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
            self.assertEqual((dist / "SHA256SUMS.txt").read_text(encoding="utf-8"),
                             asset["sha256"] + "  BatchImageExport.exe\n")
            with patch.object(updater, "_open", return_value=(dist / "latest.json").open("rb")):
                self.assertEqual(updater.check_update(metadata["version"]).tag, asset["tag"])
