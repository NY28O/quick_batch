"""只读查询完整版的正式发布记录。"""

from dataclasses import dataclass
import json
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .desktop_version import parse_release_tag


_REPOSITORY = "NY28O/quick_batch"
_API = f"https://api.github.com/repos/{_REPOSITORY}/releases"
_ASSETS = ("BatchImageExport.exe", "SHA256SUMS.txt")
_PER_PAGE = 100
_MAX_PAGES = 20
_MAX_RESPONSE = 8 * 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open(request):
    return build_opener(_NoRedirect()).open(request, timeout=10)


@dataclass(frozen=True)
class ReleaseInfo:
    tag: str
    published_at: str
    notes: str

    @property
    def page_url(self) -> str:
        parse_release_tag(self.tag)
        return f"https://github.com/{_REPOSITORY}/releases/tag/{self.tag}"


def _page(number):
    request = Request(f"{_API}?per_page={_PER_PAGE}&page={number}", headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "Quick-Batch-Desktop",
    })
    try:
        with _open(request) as response:
            data = response.read(_MAX_RESPONSE + 1)
    except HTTPError as exc:
        status = exc.code
        exc.close()
        if status in (403, 429):
            raise ValueError(f"GitHub 拒绝请求或限制查询频率（{status}），请稍后重试") from None
        raise ValueError(f"GitHub 查询失败（HTTP {status}）") from None
    except (URLError, OSError, HTTPException):
        raise ValueError("无法连接 GitHub，请检查网络或代理后重试") from None
    if len(data) > _MAX_RESPONSE:
        raise ValueError("GitHub 发布列表过大")
    try:
        rows = json.loads(data)
    except (ValueError, RecursionError):
        raise ValueError("GitHub 发布列表格式无效") from None
    if not isinstance(rows, list) or len(rows) > _PER_PAGE or not all(isinstance(row, dict) for row in rows):
        raise ValueError("GitHub 发布列表格式无效")
    return rows


def check_update(current_version: str, *, stop_event=None) -> ReleaseInfo | None:
    highest = parse_release_tag(f"v{current_version}")
    newest = None
    for number in range(1, _MAX_PAGES + 1):
        if stop_event is not None and stop_event.is_set():
            raise ValueError("已取消检查")
        rows = _page(number)
        for row in rows:
            if row.get("draft") is not False or row.get("prerelease") is not False:
                continue
            tag, published = row.get("tag_name"), row.get("published_at")
            if not isinstance(tag, str) or not isinstance(published, str) or not published:
                continue
            try:
                version = parse_release_tag(tag)
            except ValueError:
                continue
            if version > highest:
                highest, newest = version, row
        if len(rows) < _PER_PAGE:
            break
    else:
        raise ValueError("GitHub 发布列表超出查询范围，无法确认最高版本")
    if newest is None:
        return None
    assets = newest.get("assets")
    if not isinstance(assets, list):
        raise ValueError(f"{newest['tag_name']} 发布附件不完整")
    for name in _ASSETS:
        items = [item for item in assets if isinstance(item, dict) and item.get("name") == name]
        if len(items) != 1 or items[0].get("state") != "uploaded":
            raise ValueError(f"{newest['tag_name']} 发布附件不完整：{name}")
    notes = newest.get("body")
    return ReleaseInfo(newest["tag_name"], newest["published_at"], notes[:20000] if isinstance(notes, str) else "")
