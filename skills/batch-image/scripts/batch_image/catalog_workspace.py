"""原图库顶层检索和桌面请求预设。"""

import io
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from .manifest import RESERVED, TASK_ID, read_json, read_source, sha
from .preset_defaults import WARM_HOME_PRESET
from .workbench import _checked, _params, _relative, _write


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
GROUP = re.compile(r"^([0-9]+)(?:[-_\s]|$)")


@dataclass(frozen=True)
class SourceImage:
    filename: str
    group: int | None
    task_id: str


def discover_source_images(source_dir: Path, *, on_progress=None, stop_event=None) -> list[SourceImage]:
    """扫描顶层图片候选；进度包括后来跳过的同后缀文件。"""
    def check_stop():
        if stop_event is not None and stop_event.is_set():
            raise ValueError("已停止读取原图库")

    candidates, choices = [], []
    with os.scandir(_checked(source_dir)) as entries:
        for entry in entries:
            check_stop()
            if Path(entry.name).suffix.lower() in IMAGE_SUFFIXES:
                candidates.append(entry)
    total = len(candidates)
    if on_progress is not None:
        on_progress(0, total)
    for processed, entry in enumerate(candidates, 1):
        check_stop()
        try:
            info = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            info = None
        if (info is not None and stat.S_ISREG(info.st_mode)
                and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            match = GROUP.match(Path(entry.name).stem)
            choices.append((entry.name, int(match.group(1)) if match else None))
        if on_progress is not None:
            on_progress(processed, total)
    check_stop()
    choices.sort(key=lambda row: (row[1] is None, row[1], row[0].casefold(), row[0]))
    used, result = set(), []
    for filename, group in choices:
        check_stop()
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
    image_prompt = preset.get("image_prompt", "")
    if not isinstance(image_prompt, str):
        raise ValueError("逐图提示词模板须为文本")
    row = {"name": name.strip(), "prompt": prompt, "params": _params(preset.get("params", {}))}
    if image_prompt.strip():
        row["image_prompt"] = image_prompt
    return row


def list_presets(workspace: Path) -> list[dict]:
    path = _checked(Path(workspace) / "presets", missing_ok=True)
    default = _named_preset(WARM_HOME_PRESET)
    rows = {default["name"].casefold(): default}
    for item in path.glob("*.json"):
        try:
            preset = _named_preset(read_json(_checked(item)))
            if item == _preset_path(path.parent, preset["name"]):
                rows[preset["name"].casefold()] = preset
        except (OSError, ValueError, RecursionError):
            continue
    return [rows[key] for key in sorted(rows)]


def save_preset(workspace: Path, preset: dict, *, replace: bool = False) -> dict:
    row = _named_preset(preset)
    path = _checked(_preset_path(workspace, row["name"]), missing_ok=True)
    builtin = row["name"].casefold() == WARM_HOME_PRESET["name"].casefold()
    exists = path.is_file()
    if replace:
        if not exists and not builtin:
            raise ValueError("该预设已经不存在，请另存为新预设")
    elif builtin or path.exists():
        raise ValueError("已有同名预设，请使用保存修改或更换名称")
    _write(path, row, once=not exists)
    return row
