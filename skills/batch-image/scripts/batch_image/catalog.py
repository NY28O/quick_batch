"""为离线导出窗口发现批次；发现时只读取批次和请求记录。"""

from collections import Counter
from dataclasses import dataclass, replace
import os
from pathlib import Path
import re
import stat

from .export import GROUP_ID, OUTPUT_FILE, SHA256
from .manifest import RESERVED, TASK_ID, read_json
from .runner import Batch, VALID_STATES


_SMOKE_RUN = re.compile(r"gateway-smoke-[0-9]{8}-[0-9]{6}")
_STRESS_RUN = re.compile(r"prop-edit-[0-9]+-groups-[0-9]+-[0-9]+-[0-9]{8}")
_STRESS_STAGE = re.compile(r"stage-([0-9]{2})-c([0-9]+)")


@dataclass(frozen=True)
class Image:
    batch: Path
    task_id: str
    group: int | None
    source: Path
    relative: str
    sha256: str
    state: str


@dataclass(frozen=True)
class BatchEntry:
    path: Path
    name: str
    modified: float
    images: tuple[Image, ...]


@dataclass(frozen=True)
class Catalog:
    batches: tuple[BatchEntry, ...]
    skipped: int


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _plain(path, kind):
    info = path.lstat()
    if _is_link(info) or not kind(info.st_mode):
        raise ValueError("不是常规文件或目录")
    return info


def _plain_directory_path(path):
    for part in (*reversed(path.parents), path):
        _plain(part, stat.S_ISDIR)
    return path.resolve(strict=True)


def _has_entry(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _batch_name(path):
    if _SMOKE_RUN.fullmatch(path.parent.name) and path.name in {"parallel", "serial"}:
        return "网关试跑 " + {"parallel": "并行", "serial": "串行"}[path.name]
    stage_dir = path.parent if path.name == "batch" else path
    stage = _STRESS_STAGE.fullmatch(stage_dir.name)
    if (stage and stage_dir.parent.name == "throughput"
            and _STRESS_RUN.fullmatch(stage_dir.parent.parent.name)):
        return f"改图压测 阶段 {stage[1]} · {int(stage[2])} 路"
    return path.name


def _image_record(batch, task_id, group, state, output):
    if not isinstance(output, dict):
        raise ValueError("无效的图片记录")
    relative = output.get("path")
    digest = output.get("sha256")
    prefix = f"images/{task_id}/"
    if (not isinstance(relative, str) or not relative.startswith(prefix)
            or not OUTPUT_FILE.fullmatch(relative[len(prefix):])
            or not isinstance(digest, str) or not SHA256.fullmatch(digest)):
        raise ValueError("无效的图片路径或校验值")
    source = batch / relative
    _plain(source.parent, stat.S_ISDIR)
    meta = _plain(source, stat.S_ISREG)
    return Image(batch, task_id, group, source, relative, digest, state), meta.st_mtime


def _read_batch(path):
    batch = Batch(path)
    _plain(batch.states, stat.S_ISDIR)
    _plain(batch.images, stat.S_ISDIR)
    modified = max(_plain(path, stat.S_ISDIR).st_mtime, _plain(batch.snapshot, stat.S_ISREG).st_mtime)
    requests = batch.load()["requests"]
    if not isinstance(requests, list):
        raise ValueError("批次任务清单无效")
    images, seen, skipped = [], set(), 0
    for task in requests:
        task_id = task.get("id") if isinstance(task, dict) else None
        if (not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id)
                or RESERVED.fullmatch(task_id) or task_id.casefold() in seen):
            skipped += 1
            continue
        seen.add(task_id.casefold())
        try:
            state_path = batch.states / f"{task_id}.json"
            modified = max(modified, _plain(state_path, stat.S_ISREG).st_mtime)
            data = read_json(state_path)
            if not isinstance(data, dict):
                raise ValueError("请求记录无效")
            state = data.get("state")
            if not isinstance(state, str) or state not in VALID_STATES or data.get("id") != task_id:
                raise ValueError("请求记录不匹配")
            outputs = data.get("outputs", [])
            if not isinstance(outputs, list) or (state == "done" and not outputs):
                raise ValueError("请求结果清单无效")
        except (OSError, ValueError, RecursionError):
            skipped += 1
            continue
        match = GROUP_ID.fullmatch(task_id)
        group = int(match[1]) if match else None
        output_paths = set()
        for output in outputs:
            try:
                image, timestamp = _image_record(path, task_id, group, state, output)
                if image.relative in output_paths:
                    raise ValueError("同一个结果被重复登记")
            except (OSError, ValueError):
                skipped += 1
                continue
            output_paths.add(image.relative)
            modified = max(modified, timestamp)
            images.append(image)
    return BatchEntry(path, _batch_name(path), modified, tuple(images)), skipped


def discover_batches(root: Path, extra=()) -> Catalog:
    """发现 runs 内的批次，也接收显式传入的批次路径；不打开图片。"""
    root = Path(os.path.abspath(root))
    paths, skipped, seen = [], 0, set()
    try:
        root_path = _plain_directory_path(root)
    except FileNotFoundError:
        walk = []
    except (OSError, ValueError, RuntimeError):
        walk = []
        skipped += 1
    else:
        walk = [root_path]

    def add_batch(path):
        nonlocal skipped
        if path in seen:
            return
        seen.add(path)
        try:
            record, errors = _read_batch(path)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            skipped += 1
        else:
            paths.append(record)
            skipped += errors

    while walk:
        folder = walk.pop()
        try:
            if _has_entry(folder / "export.json"):
                continue
            if _has_entry(folder / "snapshot.json"):
                add_batch(folder)
                continue
            children = list(folder.iterdir())
        except OSError:
            skipped += 1
            continue
        for child in children:
            try:
                info = child.lstat()
            except OSError:
                skipped += 1
                continue
            if _is_link(info):
                skipped += 1
            elif stat.S_ISDIR(info.st_mode):
                walk.append(child)

    for entry in extra:
        try:
            path = _plain_directory_path(Path(os.path.abspath(entry)))
            if _has_entry(path / "export.json"):
                raise ValueError("导出目录不能充当批次")
        except (OSError, ValueError, RuntimeError):
            skipped += 1
            continue
        add_batch(path)

    duplicates = Counter(batch.name.casefold() for batch in paths)
    records = (
        replace(batch, name=f"{batch.name} · {batch.path}")
        if duplicates[batch.name.casefold()] > 1 else batch
        for batch in paths
    )
    return Catalog(tuple(sorted(records, key=lambda batch: (-batch.modified, str(batch.path).casefold()))), skipped)
