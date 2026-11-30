from __future__ import annotations

import base64
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import json
from pathlib import Path
import sys
from threading import Thread
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "batch-image" / "scripts"))
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+kvf0AAAAASUVORK5CYII="
)
JPEG = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffd9")
WEBP = b"RIFF\x0e\x00\x00\x00WEBPVP8L\x01\x00\x00\x00\x2f\x00"


def provider():
    try:
        return importlib.import_module("batch_image.provider")
    except ModuleNotFoundError as exc:
        if exc.name not in {"batch_image", "batch_image.provider"}:
            raise
        raise AssertionError("尚未实现生图接口适配器") from exc


class ProviderTest(unittest.TestCase):
    def test_endpoint_requires_https_or_loopback_without_credentials(self):
        p = provider()
        self.assertEqual(p.validate_endpoint("https://images.example.test/v1/"),
                         "https://images.example.test/v1")
        self.assertEqual(p.validate_endpoint("http://[::1]:3876/v1"), "http://[::1]:3876/v1")
        for value in (
            "http://images.example.test/v1", "https://user:secret@images.example.test/v1",
            "https://images.example.test/v1?", "https://images.example.test/v1?q=x",
            "https://images.example.test/v1#fragment", "https://images.example.test:99999/v1",
            "https://images.example.test/v1\r\n", "https://images.example.test\\other/v1",
            "https:///v1", "file:///v1",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                p.validate_endpoint(value)

    def test_generation_sends_confirmed_params_without_defaults(self):
        params = {"model": "configured", "prompt": "山岛", "n": 4, "custom": {"false": False}}
        route, body, kind = provider().prepare({"operation": "generate", "params": params}, [])
        self.assertEqual(route, "/images/generations")
        self.assertEqual(kind, "application/json")
        self.assertEqual(json.loads(body), params)

    def test_edit_sends_unmodified_images_mask_and_scalar_params(self):
        params = {"model": "configured", "prompt": "改背景", "n": 2, "stream": False}
        files = [("image[]", "first.png", PNG), ("image[]", "second.jpg", JPEG),
                 ("mask", "mask.png", PNG)]
        route, body, kind = provider().prepare({"operation": "edit", "params": params}, files)
        self.assertEqual(route, "/images/edits")
        upload = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + kind.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
        )
        parts = [(part.get_param("name", header="Content-Disposition"), part.get_filename(),
                  part.get_payload(decode=True)) for part in upload.iter_parts()]
        self.assertEqual(parts, [
            ("model", None, b"configured"), ("prompt", None, "改背景".encode()),
            ("n", None, b"2"), ("stream", None, b"false"), *files,
        ])

    def test_edit_rejects_injected_file_headers_and_complex_fields(self):
        p = provider()
        for params, files in (
            ({"prompt": "edit"}, [("image", "first.png\r\nX-Other: fake", PNG)]),
            ({"nested": ["not a scalar"]}, [("image", "first.png", PNG)]),
            ({"prompt": "edit"}, [("image\r\nX-Other: fake", "first.png", PNG)]),
        ):
            with self.subTest(params=params, files=files), self.assertRaises(ValueError):
                p.prepare({"operation": "edit", "params": params}, files)

    def test_decode_returns_every_inline_image_in_response_order(self):
        body = json.dumps({"data": [{"b64_json": base64.b64encode(blob).decode()}
                                    for blob in [PNG, WEBP, JPEG]]}).encode()
        self.assertEqual(provider().decode_results(body), ([(1, "png", PNG), (2, "webp", WEBP), (3, "jpg", JPEG)], []))

    def test_decode_does_not_drop_missing_malformed_or_unsupported_results(self):
        p = provider()
        valid = {"b64_json": base64.b64encode(PNG).decode()}
        for invalid in ({"url": "https://example.test/a.png"}, {"b64_json": "not base64 !"},
                        {"b64_json": "dGV4dA=="}, None):
            with self.subTest(invalid=invalid):
                self.assertEqual(p.decode_results(json.dumps({"data": [valid, invalid, valid]}).encode()),
                                 ([(1, "png", PNG), (3, "png", PNG)], [2]))
        for invalid_body in (b"not JSON", b"{}", b"null", b'{"data": []}', b'{"data": {}}'):
            with self.subTest(invalid_body=invalid_body), self.assertRaises(ValueError):
                p.decode_results(invalid_body)

    def test_send_preserves_status_and_retry_headers_when_error_body_read_fails(self):
        p = provider()

        class BrokenResponse:
            status = 429
            headers = {"Retry-After": "7", "X-Request-Id": "rate-42"}

            def read(self):
                raise OSError("connection reset while reading error body")

            def close(self):
                pass

        class FakeOpener:
            def open(self, request, timeout):
                raise importlib.import_module("urllib.error").HTTPError(
                    request.full_url, 429, "Too Many Requests", BrokenResponse.headers, BrokenResponse()
                )

        req = ("/images/generations", b'{"n":1}', "application/json")
        with patch("batch_image.provider.build_opener", return_value=FakeOpener()):
            result = p.send("https://images.example.test/v1", "test-token", req, 2)
        self.assertEqual((result.status, result.request_id, result.retry_after), (429, "rate-42", "7"))

    def test_send_preserves_http_status_and_does_not_follow_redirect(self):
        p = provider()
        received = []

        class Gateway(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append((self.path, self.headers.get("Authorization"),
                                 self.rfile.read(int(self.headers["Content-Length"]))))
                if self.path == "/v1/images/generations":
                    self.send_response(307)
                    self.send_header("Location", "/must-not-follow")
                    self.send_header("X-Request-Id", "provider-request-307")
                    self.send_header("Retry-After", "2")
                    self.end_headers()
                    self.wfile.write(b"redirect body")
                else:
                    self.send_response(200)
                    self.end_headers()

            def log_message(self, format, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                req = ("/images/generations", b'{"n":2}', "application/json")
                result = p.send(f"http://127.0.0.1:{server.server_port}/v1", "test-token", req, 2)
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual(received, [("/v1/images/generations", "Bearer test-token", b'{"n":2}')])
        self.assertEqual((result.status, result.body, result.request_id, result.retry_after),
                         (307, b"redirect body", "provider-request-307", "2"))


if __name__ == "__main__":
    unittest.main()
