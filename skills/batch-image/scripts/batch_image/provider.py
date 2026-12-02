from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from http.client import HTTPException
import json
from pathlib import PurePath, PureWindowsPath
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4


_ROUTES = {"generate": "/images/generations", "edit": "/images/edits"}
_FILE_FIELDS = {"image", "image[]", "mask"}
_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
_FIELD_NAME = re.compile(r"[A-Za-z0-9_.\[\]-]+")


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes
    request_id: str | None
    retry_after: str | None


def validate_endpoint(value: str) -> str:
    if not isinstance(value, str) or not value or any(
        char in "\\?#" or not 33 <= ord(char) <= 126 for char in value
    ):
        raise ValueError("生图服务地址必须使用有效的 URL，不含空格、查询参数或片段。")
    try:
        parts = urlsplit(value)
        parts.port  # urlsplit 在访问 port 时才检查范围和格式。
    except ValueError:
        raise ValueError("生图服务地址无效。") from None
    if (
        not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or (
            parts.scheme != "https"
            and not (parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1", "::1"})
        )
    ):
        raise ValueError("生图服务地址应使用 HTTPS 或本机 HTTP 地址，不能嵌入凭据。")
    return value.rstrip("/")


def _scalar(value: object) -> bytes:
    if isinstance(value, str):
        return value.encode("utf-8")
    if type(value) in (int, float, bool):
        return json.dumps(value, allow_nan=False).encode("ascii")
    raise ValueError("改图参数只支持字符串、数字或布尔值。")


def _upload_header(field: str, basename: str) -> bytes:
    if field not in _FILE_FIELDS:
        raise ValueError("改图文件字段只支持 image、image[] 或 mask。")
    if (
        not basename
        or basename in {".", ".."}
        or PurePath(basename).name != basename
        or PureWindowsPath(basename).name != basename
        or any(ord(char) < 32 or ord(char) == 127 for char in basename)
    ):
        raise ValueError("改图文件名不能包含路径或控制字符。")
    mime = _MIME.get(PurePath(basename).suffix.lower(), "application/octet-stream")
    safe_name = basename.replace('"', r'\"')
    return (
        f'Content-Disposition: form-data; name="{field}"; filename="{safe_name}"\r\n'
        f"Content-Type: {mime}"
    ).encode("utf-8")


def prepare(task: dict, inputs: list[tuple[str, str, bytes]]) -> tuple[str, bytes, str]:
    operation = task["operation"]
    if operation not in _ROUTES:
        raise ValueError("只支持 generate 或 edit 生图请求。")
    route = _ROUTES[operation]
    params = task["params"]
    if operation == "generate":
        if inputs:
            raise ValueError("文生图请求不接受本地文件。")
        body = json.dumps(params, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return route, body, "application/json"

    if not any(field in {"image", "image[]"} for field, _, _ in inputs):
        raise ValueError("改图请求至少需要一张输入图片。")
    parts = []
    for name, value in params.items():
        if not _FIELD_NAME.fullmatch(name) or name in _FILE_FIELDS:
            raise ValueError("改图参数名称无效；图片和蒙版应通过文件字段提供。")
        header = f'Content-Disposition: form-data; name="{name}"'.encode("ascii")
        parts.append((header, _scalar(value)))
    parts.extend((_upload_header(field, basename), blob) for field, basename, blob in inputs)

    boundary = uuid4().hex
    marker = f"--{boundary}".encode("ascii")
    body = b"".join(marker + b"\r\n" + header + b"\r\n\r\n" + content + b"\r\n"
                    for header, content in parts) + marker + b"--\r\n"
    return route, body, f"multipart/form-data; boundary={boundary}"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_response(response) -> Response:
    try:
        body = response.read()
    except (OSError, HTTPException, ValueError):
        # HTTP 状态和 Retry-After 比错误正文更重要；正文读失败时保留可续跑信息。
        body = b""
    return Response(
        status=response.status,
        body=body,
        request_id=response.headers.get("X-Request-Id"),
        retry_after=response.headers.get("Retry-After"),
    )


def send(endpoint: str, api_key: str, request: tuple[str, bytes, str], timeout: float) -> Response:
    endpoint = validate_endpoint(endpoint)
    route, body, content_type = request
    if route not in _ROUTES.values():
        raise ValueError("生图接口路径无效。")
    req = Request(endpoint + route, data=body, method="POST", headers={
        "Authorization": f"Bearer {api_key}",
        "Content-Type": content_type,
        "Accept": "application/json",
    })
    handlers = [_NoRedirect()]
    if urlsplit(endpoint).scheme == "http":
        handlers.append(ProxyHandler({}))
    try:
        try:
            with build_opener(*handlers).open(req, timeout=timeout) as response:
                return _read_response(response)
        except HTTPError as exc:
            try:
                return _read_response(exc)
            finally:
                exc.close()
    except HTTPException:
        raise OSError("生图服务返回的 HTTP 响应不完整或无效。") from None


def _extension(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    raise ValueError("生图服务未返回可识别的 PNG、JPEG 或 WebP。")


def decode_results(body: bytes) -> tuple[list[tuple[int, str, bytes]], list[int]]:
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("生图服务响应不是有效的 JSON。") from None
    return decode_image_payload(payload)


def decode_image_payload(payload: object) -> tuple[list[tuple[int, str, bytes]], list[int]]:
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items:
        raise ValueError("生图服务未返回图片列表。")
    images, invalid = [], []
    for index, item in enumerate(items, start=1):
        inline = item.get("b64_json") if isinstance(item, dict) else None
        if not isinstance(inline, str) or not inline:
            invalid.append(index)
            continue
        try:
            data = base64.b64decode(inline, validate=True)
            images.append((index, _extension(data), data))
        except (ValueError, binascii.Error):
            invalid.append(index)
    return images, invalid
