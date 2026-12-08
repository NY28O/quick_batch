"""从官方发布附件检查完整版更新，并保存上次确认的结果。"""

from dataclasses import dataclass
from datetime import datetime
import json
from http.client import HTTPException
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .desktop_version import parse_release_tag


RELEASES_URL = "https://github.com/NY28O/quick_batch/releases"
MANIFEST_NAME = "latest.json"
MANIFEST_SCHEMA = 1
UPDATE_CHANNEL = "quick-batch-windows-x64"
RELEASE_ASSETS = ("BatchImageExport.exe", "SHA256SUMS.txt")
MAX_NOTES = 20000
_MANIFEST_URL = f"{RELEASES_URL}/latest/download/{MANIFEST_NAME}"
_MAX_RESPONSE = 128 * 1024


def _download_tag(url):
    parts = urlsplit(url)
    base = urlsplit(RELEASES_URL)
    prefix = f"{base.path}/download/"
    suffix = f"/{MANIFEST_NAME}"
    if (parts.scheme != "https" or parts.netloc != base.netloc or parts.query or parts.fragment
            or not parts.path.startswith(prefix) or not parts.path.endswith(suffix)):
        return None
    tag = parts.path[len(prefix):-len(suffix)]
    try:
        parse_release_tag(tag)
    except ValueError:
        return None
    return tag


class _ReleaseRedirect(HTTPRedirectHandler):
    tag = None

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.full_url == _MANIFEST_URL:
            self.tag = _download_tag(newurl)
            allowed = self.tag is not None
        else:
            parts = urlsplit(newurl)
            allowed = (_download_tag(req.full_url) is not None and parts.scheme == "https"
                       and parts.netloc == "release-assets.githubusercontent.com"
                       and parts.path.startswith("/github-production-release-asset/"))
        if not allowed:
            raise ValueError("GitHub 更新清单跳转地址无效")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(request):
    redirect = _ReleaseRedirect()
    response = build_opener(redirect).open(request, timeout=5)
    response.release_tag = redirect.tag
    return response


@dataclass(frozen=True)
class ReleaseInfo:
    tag: str
    notes: str
    sha256: str

    @property
    def page_url(self) -> str:
        parse_release_tag(self.tag)
        return f"{RELEASES_URL}/tag/{self.tag}"

    def is_newer_than(self, current_version: str) -> bool:
        return parse_release_tag(self.tag) > parse_release_tag(f"v{current_version}")

    def to_manifest(self) -> dict:
        return {"schema": MANIFEST_SCHEMA, "channel": UPDATE_CHANNEL, "tag": self.tag,
                "notes": self.notes, "assets": list(RELEASE_ASSETS), "sha256": self.sha256}


def _parse_manifest(data) -> ReleaseInfo:
    if not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != MANIFEST_SCHEMA:
        raise ValueError("GitHub 更新清单格式无效")
    if data.get("channel") != UPDATE_CHANNEL:
        raise ValueError("GitHub 更新清单不属于完整版更新渠道")
    tag, notes, digest = data.get("tag"), data.get("notes"), data.get("sha256")
    if not isinstance(tag, str):
        raise ValueError("GitHub 更新清单版本无效")
    parse_release_tag(tag)
    if data.get("assets") != list(RELEASE_ASSETS):
        raise ValueError("GitHub 更新清单缺少正式发布附件")
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("GitHub 更新清单 SHA-256 无效")
    if not isinstance(notes, str):
        raise ValueError("GitHub 更新清单发布说明格式无效")
    try:
        notes.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("GitHub 更新清单发布说明格式无效") from None
    return ReleaseInfo(tag, notes[:MAX_NOTES], digest)


def _read_json(stream):
    data = stream.read(_MAX_RESPONSE + 1)
    if len(data) > _MAX_RESPONSE:
        raise ValueError("GitHub 更新清单过大")
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError("GitHub 更新清单格式无效") from None


def check_update(current_version: str, *, stop_event=None) -> ReleaseInfo:
    parse_release_tag(f"v{current_version}")
    request = Request(_MANIFEST_URL, headers={"Accept": "application/json", "User-Agent": "Quick-Batch-Desktop"})
    for attempt in range(2):
        if stop_event is not None and stop_event.is_set():
            raise ValueError("已取消检查")
        try:
            with _open(request) as response:
                release = _parse_manifest(_read_json(response))
                expected_tag = getattr(response, "release_tag", None)
                if expected_tag is not None and release.tag != expected_tag:
                    raise ValueError("GitHub 更新清单与正式发布版本不一致")
        except HTTPError as exc:
            status = exc.code
            exc.close()
            if status == 404:
                raise ValueError("GitHub 正式发布未提供更新清单") from None
            if status not in (500, 502, 503, 504) or attempt:
                raise ValueError(f"GitHub 更新清单查询失败（HTTP {status}）") from None
        except (URLError, OSError, HTTPException):
            if attempt:
                raise ValueError("无法连接 GitHub，请检查网络或代理后重试") from None
        else:
            if stop_event is not None and stop_event.is_set():
                raise ValueError("已取消检查")
            return release
        if stop_event is None:
            sleep(0.5)
        elif stop_event.wait(0.5):
            raise ValueError("已取消检查")


def load_last_check(path: Path) -> tuple[ReleaseInfo, datetime] | None:
    try:
        with path.open("rb") as stream:
            data = _read_json(stream)
        checked_at = datetime.fromisoformat(data["checked_at"])
        if checked_at.tzinfo is not None:
            return _parse_manifest(data["manifest"]), checked_at.astimezone()
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        pass
    return None


def save_last_check(path: Path, release: ReleaseInfo, checked_at: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            json.dump({"checked_at": checked_at.isoformat(), "manifest": release.to_manifest()},
                      stream, ensure_ascii=False)
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
