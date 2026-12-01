"""原图库顶层检索和桌面请求预设。"""

import io
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from .manifest import RESERVED, TASK_ID, read_json, read_source, sha
from .workbench import _checked, _params, _relative, _write


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
GROUP = re.compile(r"^([0-9]+)(?:[-_\s]|$)")


@dataclass(frozen=True)
class SourceImage:
    filename: str
    group: int | None
    task_id: str


def discover_source_images(source_dir: Path) -> list[SourceImage]:
    choices = []
    with os.scandir(_checked(source_dir)) as entries:
        for entry in entries:
            path = Path(entry.name)
            if path.suffix.lower() not in IMAGE_SUFFIXES:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                continue
            match = GROUP.match(path.stem)
            choices.append((entry.name, int(match.group(1)) if match else None))
    choices.sort(key=lambda row: (row[1] is None, row[1], row[0].casefold(), row[0]))
    used, result = set(), []
    for filename, group in choices:
        stem = Path(filename).stem
        task_id = stem
        prefix = "image-" + sha(filename.encode("utf-8", "surrogatepass"))[:24]
        if not TASK_ID.fullmatch(stem) or RESERVED.fullmatch(stem):
            task_id = prefix
        i = 1
        while task_id.lower() in used:
            task_id = f"{prefix}-{i}"
            i += 1
        used.add(task_id.lower())
        result.append(SourceImage(filename, group, task_id))
    return result


def filter_source_images(images: list[SourceImage], filename: str = "", group: int | None = None) -> list[SourceImage]:
    query = filename.strip().casefold()
    return [row for row in images if query in row.filename.casefold() and (group is None or row.group == group)]


def make_thumbnail(source_dir: Path, image: SourceImage, edge: int = 72) -> bytes:
    from PIL import Image

    relative = _relative(image.filename)
    if len(relative.parts) != 1:
        raise ValueError("原图必须在所选图库顶层")
    data = read_source(_checked(Path(source_dir) / relative))
    with Image.open(io.BytesIO(data)) as opened:
        opened.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        with io.BytesIO() as result:
            opened.convert("RGBA").save(result, format="PNG")
            return result.getvalue()


def _preset_path(workspace: Path, name: str) -> Path:
    return Path(workspace) / "presets" / (sha(name.casefold().encode("utf-8")) + ".json")


def _named_preset(preset: dict) -> dict:
    if not isinstance(preset, dict):
        raise ValueError("预设格式无效")
    name, prompt = preset.get("name"), preset.get("prompt")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
        raise ValueError("预设名称须为 1 至 80 个字符")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("保存预设前请填写批量提示词")
    return {"name": name.strip(), "prompt": prompt, "params": _params(preset.get("params", {}))}


def list_presets(workspace: Path) -> list[dict]:
    path = _checked(Path(workspace) / "presets", missing_ok=True)
    if not path.exists():
        return []
    rows = []
    for item in path.glob("*.json"):
        try:
            preset = _named_preset(read_json(_checked(item)))
            if item == _preset_path(path.parent, preset["name"]):
                rows.append(preset)
        except (OSError, ValueError, RecursionError):
            continue
    return sorted(rows, key=lambda row: row["name"].casefold())


def save_preset(workspace: Path, preset: dict, *, replace: bool = False) -> dict:
    row = _named_preset(preset)
    path = _preset_path(workspace, row["name"])
    if replace:
        if not _checked(path, missing_ok=True).is_file():
            raise ValueError("该预设已经不存在，请另存为新预设")
    elif _checked(path, missing_ok=True).exists():
        raise ValueError("已有同名预设，请使用保存修改或更换名称")
    _write(path, row, once=not replace)
    return row
