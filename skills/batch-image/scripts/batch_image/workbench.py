"""桌面工作台的本地快照与批次资源登记。"""

from __future__ import annotations

import io
import json
from contextlib import contextmanager
from datetime import datetime
import os
import re
import stat
import tempfile
import threading
import uuid
from pathlib import Path

from .manifest import MAX_INPUT, RESERVED, TASK_ID, canonical, read_json, read_source, sha
from .runner import batch_lock


_RUNTIME_KEYS = {
    "model", "background", "transparent_background", "concurrency", "max_concurrency",
    "scheduler",
}
_LOCAL_KINDS = ("raw", "restore", "compare", "exports")
_RUN_ID = re.compile(r"[0-9a-f]{32}")
_BATCH_NAME = re.compile(r"(\d{8}-\d{6})-[0-9a-f]{8}")
_BATCH_TIME = "%Y-%m-%d %H:%M:%S"
_BATCH_FILES = {
    "candidate.json", "first-send.json", "detection-report.json", "resources.json", ".lock",
}
_BATCH_DIRS = {"runs", "export-receipts", "probes"}
_RUN_FILES = {
    "run.json", "snapshot.json",
    "timing-events.jsonl", "timing.json", "performance.json", "scheduler.json",
    "cooldown.json", "restore-report.json",
}
_RUN_OUTPUT_DIRS = {"raw", "restore", "compare"}
_RAW_FILE = re.compile(r"\d{3}\.(?:png|jpg|jpeg|webp)")
_RESTORE_FILE = re.compile(r"(?:\d{3}|缺项)(?:-深色)?(?:__\d+)?\.png")
_PROBE_FILE = re.compile(r"[0-9a-f]{64}\.json")
_RECEIPT_FILE = re.compile(r"[0-9a-f]{32}\.json")
GROUP_LABELS = {"edit": "逐张改图", "shared": "共用一张参考图", "text": "纯文生图"}
_REFERENCE_FIELDS = ("reference_path", "reference_sha256", "reference_size")
_registry_guard = threading.Lock()


def _batch_lock_path(folder: Path) -> Path:
    # 将锁放在批次外：Windows 不能移动内部仍有锁文件打开的目录。
    return _checked(folder.parent / f".{folder.name}.lock", missing_ok=True)


@contextmanager
def batch_operation(batch_dir: Path):
    """桌面提交、恢复、导出与清理使用同一个批次锁。"""
    folder = _checked(batch_dir)
    _checked(folder / ".lock", missing_ok=True)
    if folder.parent.name == "batches" and _BATCH_NAME.fullmatch(folder.name):
        with batch_lock(folder, lock_path=_batch_lock_path(folder)):
            # 兼容仍根据目录内锁运行的旧版工作台。
            _checked(folder)
            with batch_lock(folder):
                yield
    else:
        with batch_lock(folder):
            yield


def list_workbench_batches(workspace: Path) -> list[tuple[Path, dict]]:
    root = _checked(Path(workspace) / "batches", missing_ok=True)
    found = []
    if root.is_dir():
        for path in sorted(root.iterdir(), reverse=True):
            try:
                found.append((path, load_candidate_snapshot(path)))
            except (OSError, ValueError, TypeError):
                continue
    return found


def list_workbench_runs(batch_dir: Path) -> list[dict]:
    root = _checked(Path(batch_dir) / "runs", missing_ok=True)
    found = []
    if root.is_dir():
        for path in root.iterdir():
            try:
                found.append((_checked(path / "run.json").stat().st_mtime_ns, load_run_snapshot(batch_dir, path.name)))
            except (OSError, ValueError, TypeError):
                continue
    return [row for _, row in sorted(found, key=lambda row: row[0], reverse=True)]


def _first_http_at(batch_dir, run_id):
    try:
        folder = _run_path(batch_dir, run_id)
        with _checked(folder / "timing-events.jsonl").open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                row = json.loads(line)
                at = row.get("at")
                if row.get("event") == "http_started" and type(at) in (float, int) and 0 < at < 32503680000:
                    return at
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return None


def first_batch_send(batch_dir, *, include_history=True):
    try:
        record = read_json(_checked(Path(batch_dir) / "first-send.json"))
        return record["at"], record["local_date"]
    except (OSError, TypeError, ValueError, KeyError):
        pass
    if include_history:
        at = min((value for run in list_workbench_runs(batch_dir)
                  if not (run.get("retry_of") or run["scheduler"].get("source_run_id"))
                  and (value := _first_http_at(batch_dir, run["run_id"])) is not None), default=None)
        if at is not None:
            return at, datetime.fromtimestamp(at).date().isoformat()
    return None


def record_first_batch_send(batch_dir):
    if first_batch_send(batch_dir, include_history=False):
        return
    result = first_batch_send(batch_dir)
    if result:
        at, local_date = result
        _write(Path(batch_dir) / "first-send.json", {"at": at, "local_date": local_date})


def list_batch_choices(workspace):
    choices = []
    for path, candidate in list_workbench_batches(workspace):
        preset = candidate.get("preset")
        group = (preset.get("name") if isinstance(preset, dict) else None) or "未命名模板"
        if not isinstance(group, str):
            group = "未命名模板"
        created = _creation_time(path, candidate)
        label = f"{group} · {created.strftime(_BATCH_TIME) if created else '创建时间未知'}"
        sort_time = (created - datetime.min).total_seconds() if created else -1
        choices.append((group.casefold(), -sort_time, path.name,
                        (path, candidate, label, group)))
    return [row[3] for row in sorted(choices, key=lambda row: row[:3])]


def _creation_time(path, candidate):
    try:
        return datetime.strptime(candidate.get("created_local"), _BATCH_TIME)
    except (TypeError, ValueError):
        pass
    match = _BATCH_NAME.fullmatch(path.name)
    if match:
        try:
            return datetime.strptime(match[1], "%Y%m%d-%H%M%S")
        except ValueError:
            pass
    try:
        info = _checked(path / "candidate.json").stat()
        return datetime.fromtimestamp(getattr(info, "st_birthtime", info.st_mtime))
    except (OSError, ValueError, OverflowError):
        return None


def _batch_tree_entry(child, is_dir, allowed):
    mode = _checked(child).lstat().st_mode
    if not ((stat.S_ISDIR(mode) if is_dir else stat.S_ISREG(mode)) and allowed):
        raise ValueError(f"批次包含未知{'目录' if stat.S_ISDIR(mode) else '文件'}：{child.name}")


def _validate_recyclable_run(folder, run_dir):
    _batch_tree_entry(run_dir, True, _RUN_ID.fullmatch(run_dir.name))
    run = load_run_snapshot(folder, run_dir.name)
    task_ids = run.get("selected_ids")
    if not isinstance(task_ids, list) or not all(isinstance(key, str) and TASK_ID.fullmatch(key) for key in task_ids):
        raise ValueError(f"批次运行任务记录无效：{run_dir.name}")
    tasks = set(task_ids)
    for child in run_dir.iterdir():
        if child.name == "requests":
            _batch_tree_entry(child, True, True)
            for request in child.iterdir():
                _batch_tree_entry(request, False, request.suffix == ".json" and request.stem in tasks)
        elif child.name in _RUN_OUTPUT_DIRS:
            _batch_tree_entry(child, True, True)
            pattern = _RAW_FILE if child.name == "raw" else _RESTORE_FILE
            for output in child.iterdir():
                _batch_tree_entry(output, True, output.name in tasks)
                for item in output.iterdir():
                    _batch_tree_entry(item, False, pattern.fullmatch(item.name))
        else:
            _batch_tree_entry(child, False, child.name in _RUN_FILES)


def _validate_recyclable_tree(folder):
    for child in folder.iterdir():
        if child.name in _BATCH_DIRS:
            _batch_tree_entry(child, True, True)
            if child.name == "runs":
                for run_dir in child.iterdir():
                    _validate_recyclable_run(folder, run_dir)
            else:
                pattern = _PROBE_FILE if child.name == "probes" else _RECEIPT_FILE
                for entry in child.iterdir():
                    _batch_tree_entry(entry, False, pattern.fullmatch(entry.name))
        else:
            _batch_tree_entry(child, False, child.name in _BATCH_FILES)


def recycle_workbench_batch(workspace: Path, batch: Path, move_to_trash) -> None:
    """只将本工作区创建的完整批次交给系统回收站。"""
    root = _checked(Path(workspace) / "batches")
    if ".." in Path(batch).parts:
        raise ValueError("批次路径不能包含上级导航")
    folder = _checked(batch)
    if folder.parent != root or not _BATCH_NAME.fullmatch(folder.name):
        raise ValueError("只能删除工作台批次目录")

    def validate():
        load_candidate_snapshot(folder)
        for sibling in root.iterdir():
            if not (_BATCH_NAME.fullmatch(sibling.name) or (sibling / "candidate.json").is_file()):
                continue
            try:
                candidate = load_candidate_snapshot(sibling)
            except (OSError, ValueError, TypeError) as exc:
                raise ValueError(f"无法核对批次的原图或参考图位置：{sibling.name}") from exc
            paths = (candidate["source_dir"], *(row.get("reference_path") for row in candidate["selected"]))
            for path in paths:
                if not path:
                    continue
                protected = Path(os.path.abspath(path))
                if protected.is_relative_to(folder) or folder.is_relative_to(protected):
                    raise ValueError("批次目录与原图库或共用参考图重叠，无法删除")
        _validate_recyclable_tree(folder)

    def recycle(identity):
        current = _checked(folder).stat()
        if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
            raise ValueError("批次目录已被替换，请刷新后重试")
        if not move_to_trash(folder) or folder.exists():
            raise OSError("无法将批次移入系统回收站")

    with batch_lock(folder, lock_path=_batch_lock_path(folder)):
        identity = _checked(folder).stat()
        _checked(folder / ".lock", missing_ok=True)
        with batch_lock(folder):
            validate()
            if os.name != "nt":
                recycle(identity)
                return
        # Windows 拒绝回收仍打开锁文件的目录；关闭后立即从原路径回收。
        recycle(identity)


def previously_submitted_ids(batch_dir, *, resume_run_id=None):
    """新运行排除所有已分配任务；续跑排除本重跑链以外已派发的任务。"""
    submitted = set()
    runs = list_workbench_runs(batch_dir)
    ignored = set()
    if resume_run_id is not None:
        by_id = {run["run_id"]: run for run in runs}
        current = resume_run_id
        while isinstance(current, str) and current in by_id and current not in ignored:
            ignored.add(current)
            run = by_id[current]
            current = run.get("retry_of") or run["scheduler"].get("source_run_id")
    for run in runs:
        if run["run_id"] in ignored:
            continue
        folder = _run_path(batch_dir, run["run_id"])
        if not _checked(folder / "snapshot.json", missing_ok=True).is_file():
            continue
        if resume_run_id is None:
            submitted.update(run["selected_ids"])
        else:
            for task_id in run["selected_ids"]:
                try:
                    state = read_json(_checked(folder / "requests" / f"{task_id}.json"))
                    if state.get("state") not in {"pending", "blocked"}:
                        submitted.add(task_id)
                except (OSError, ValueError, AttributeError):
                    submitted.add(task_id)
    return submitted


def _checked(path: Path, *, missing_ok: bool = False) -> Path:
    """检查实际路径各层，不跟随符号链接或 Windows 目录连接点。"""
    path = Path(os.path.abspath(path))
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            if not missing_ok:
                raise
        else:
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise ValueError(f"路径包含链接：{part}")
    return path


def _relative(value) -> Path:
    path = Path(value)
    if path.anchor or not path.parts or any(
        part == ".." or ":" in part or part.endswith((" ", ".")) for part in path.parts
    ):
        raise ValueError(f"需要安全的相对路径：{value}")
    return path


def _write(path: Path, doc, *, once: bool = True) -> None:
    content = canonical(doc) + b"\n"
    _checked(path, missing_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".quick-batch-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            if once:
                os.link(temporary, path)
            else:
                os.replace(temporary, path)
        except FileExistsError as exc:
            raise ValueError(f"快照已存在：{path}") from exc
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)


def _object(value, label: str) -> dict:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError(f"{label}须为 JSON 对象")
    try:
        return json.loads(canonical(value))
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError(f"{label}包含无效值") from exc


def _params(value) -> dict:
    return {key: val for key, val in _object(value, "请求参数").items()
            if key not in _RUNTIME_KEYS and key != "prompt"}


def compose_preset_prompt(batch_prompt: str, image_prompt: str = "") -> str:
    if not isinstance(batch_prompt, str) or not isinstance(image_prompt, str):
        raise ValueError("批量提示词和逐图模板须为文本")
    if not image_prompt.strip():
        return batch_prompt
    if not batch_prompt.strip():
        return image_prompt
    return batch_prompt.rstrip() + "\n\n" + image_prompt.lstrip()


def _source(path: Path, task: dict) -> tuple[Path, bytes]:
    try:
        source = _checked(path / _relative(task["path"]))
        return source, read_source(source)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise ValueError(f"无法读取候选原图：{task.get('id')}") from exc


def _reference(path: Path, task_id: str) -> tuple[Path, bytes]:
    try:
        path = _checked(path)
        return path, read_source(path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取候选共用参考图：{task_id}") from exc


def _image_size(data: bytes, label: str) -> dict:
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            image.verify()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError(f"{label}无效") from exc
    return {"width": width, "height": height}


def _check_input_size(original: int, reference: int, task_id: str) -> None:
    if original + reference > MAX_INPUT:
        raise ValueError(f"单个请求输入文件总大小超过 50 MiB：{task_id}")


def create_candidate_snapshot(source_dir: Path | None, selected: list[dict], preset: dict, batch_dir: Path) -> dict:
    """selected 每项为 id、相对 path，以及可选的 prompt 和 params 覆盖。"""
    source_dir = _checked(source_dir) if source_dir is not None else None
    batch_dir = _checked(batch_dir, missing_ok=True)
    if source_dir is not None and (not source_dir.is_dir() or batch_dir.is_relative_to(source_dir)):
        raise ValueError("批次目录不能位于原图库内")
    if not isinstance(selected, list) or not selected:
        raise ValueError("至少选择一张图片")

    preset = _object(preset, "预设")
    frozen_preset = {
        key: preset[key] for key in ("name", "prompt", "image_prompt") if key in preset
    }
    default_prompt = compose_preset_prompt(preset.get("prompt", ""), preset.get("image_prompt", ""))
    # 兼容平铺预设，落盘统一为显式参数对象。
    defaults = _params({key: val for key, val in preset.items() if key not in {*frozen_preset, "params"}})
    defaults.update(_params(preset.get("params", {})))
    frozen_preset["params"] = defaults
    rows, seen, sources, groups = [], set(), {}, {}
    references = {}
    for task in selected:
        if not isinstance(task, dict):
            raise ValueError("候选项须为任务对象")
        task_id = task.get("id")
        if (not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id) or RESERVED.fullmatch(task_id)
                or task_id.lower() in seen):
            raise ValueError(f"候选任务 ID 无效或重复：{task_id}")
        seen.add(task_id.lower())
        prompt = task.get("prompt", default_prompt)
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError(f"候选任务没有有效提示词：{task_id}")
        task_params = _params(task.get("params", {}))
        params = {**defaults, **task_params}
        kind = task.get("group_kind", "edit")
        if kind not in GROUP_LABELS:
            raise ValueError("未知任务组类型")
        path = task.get("path")
        reference_identity = {}
        if "reference_path" in task and kind != "shared":
            raise ValueError("仅共享任务可以指定共用参考图")
        if any(field in task for field in _REFERENCE_FIELDS[1:]):
            raise ValueError("共用参考图的校验值和尺寸由冻结时生成")
        if kind == "text":
            if path is not None:
                raise ValueError("纯文生图任务无需参考图")
            identity = {"path": None, "sha256": None, "size": None}
        else:
            if source_dir is None or not isinstance(path, (str, Path)):
                raise ValueError("改图任务须提供原图路径")
            key = _relative(path).as_posix()
            if key not in sources:
                source, data = _source(source_dir, task)
                sources[key] = ({"path": source.relative_to(source_dir).as_posix(), "sha256": sha(data),
                                 "size": _image_size(data, f"候选原图 {source}")}, len(data))
            identity, source_bytes = sources[key]
            if kind == "shared" and "reference_path" in task:
                value = task["reference_path"]
                if (not isinstance(value, (str, Path)) or not Path(value).is_absolute()
                        or ".." in Path(value).parts):
                    raise ValueError(f"共用参考图必须是绝对路径：{task_id}")
                reference = Path(value)
                if reference not in references:
                    reference_path, reference_data = _reference(reference, task_id)
                    references[reference] = ({
                        "reference_path": str(reference_path),
                        "reference_sha256": sha(reference_data),
                        "reference_size": _image_size(reference_data, f"候选共用参考图 {task_id}"),
                    }, len(reference_data))
                reference_identity, reference_bytes = references[reference]
                _check_input_size(source_bytes, reference_bytes, task_id)
        if kind in {"shared", "text"} or "n" in task_params:
            params.pop("num_images", None)
        if kind in {"shared", "text"}:
            params["n"] = task_params.get("n", 1)
        row = {"id": task_id, "prompt": prompt, "params": params, **identity, **reference_identity}
        if "group_kind" in task:
            group_id = task.get("group_id", kind)
            group_name = task.get("group_name", GROUP_LABELS[kind])
            name = task.get("name", Path(path).name if path else task_id)
            if (not isinstance(group_id, str) or not TASK_ID.fullmatch(group_id)
                    or any(not isinstance(value, str) or not value.strip() for value in (group_name, name))):
                raise ValueError("任务组标识或名称无效")
            shared_identity = (reference_identity or identity["path"]) if kind == "shared" else None
            signature = (kind, group_name, shared_identity)
            if groups.setdefault(group_id, signature) != signature:
                raise ValueError("同一任务组须使用一致的类型、名称和共用参考图")
            row.update(group_id=group_id, group_kind=kind, group_name=group_name, name=name)
        rows.append(row)
    result = {"schema": 1, "source_dir": str(source_dir) if source_dir else None,
              "created_local": datetime.now().strftime(_BATCH_TIME),
              "selected": rows, "preset": frozen_preset}
    _write(batch_dir / "candidate.json", result)
    return result


def load_candidate_snapshot(batch_dir: Path) -> dict:
    result = read_json(_checked(Path(batch_dir) / "candidate.json"))
    if (not isinstance(result, dict) or result.get("schema") != 1
            or not isinstance(result.get("selected"), list)
            or not result["selected"] or not all(
                isinstance(row, dict) and isinstance(row.get("id"), str) for row in result["selected"]
            )):
        raise ValueError("候选快照格式无效")
    source = result.get("source_dir")
    if not (isinstance(source, str) and Path(source).is_absolute()) and (
            source is not None or any(row.get("group_kind") != "text" for row in result["selected"])):
        raise ValueError("候选快照原图库无效")
    groups, shared = {}, set()
    for row in result["selected"]:
        kind = row.get("group_kind", "edit")
        group_id = row.get("group_id", kind)
        present = [field in row for field in _REFERENCE_FIELDS]
        if any(present):
            if kind != "shared" or not all(present):
                raise ValueError("共用参考图字段必须成组存在")
            path = row["reference_path"]
            size = row["reference_size"]
            if (not isinstance(path, str) or not Path(path).is_absolute()
                    or ".." in Path(path).parts
                    or not isinstance(row["reference_sha256"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", row["reference_sha256"])
                    or not isinstance(size, dict) or set(size) != {"width", "height"}
                    or not all(type(size[key]) is int and size[key] > 0 for key in size)):
                raise ValueError("共用参考图字段无效")
            if not isinstance(group_id, str) or not TASK_ID.fullmatch(group_id):
                raise ValueError("共用参考图任务组标识无效")
            shared.add(group_id)
            signature = (kind, row.get("group_name"), path, row["reference_sha256"], size)
        else:
            signature = None
        if isinstance(group_id, str):
            groups.setdefault(group_id, []).append(signature)
    for group_id in shared:
        signatures = groups[group_id]
        if any(signature != signatures[0] for signature in signatures[1:]):
            raise ValueError("同一任务组须使用一致的类型、名称和共用参考图")
    return result


def _selected(candidate: dict, ids: list[str]) -> list[dict]:
    available = {row["id"]: row for row in candidate["selected"]}
    if (not isinstance(ids, list) or not ids
            or any(not isinstance(value, str) or value not in available for value in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("运行至少选择一个候选任务，且所选 ID 不可重复")
    return [available[task_id] for task_id in ids]


def _verify(candidate: dict, ids: list[str]) -> list[dict]:
    source_dir = Path(candidate["source_dir"]) if candidate.get("source_dir") else None
    jobs, checked = [], {}
    references = {}
    for task in _selected(candidate, ids):
        if task.get("group_kind") == "text":
            jobs.append({**task, "source_path": None})
            continue
        key = task["path"]
        if key not in checked:
            path, data = _source(source_dir, task)
            checked[key] = (path, sha(data), len(data))
        path, digest, source_bytes = checked[key]
        if digest != task.get("sha256"):
            raise ValueError(f"候选原图已变更：{task['id']}")
        if task.get("group_kind") == "shared" and "reference_path" in task:
            reference = task["reference_path"]
            if reference not in references:
                _, reference_data = _reference(Path(reference), task["id"])
                references[reference] = (sha(reference_data), len(reference_data))
            reference_digest, reference_bytes = references[reference]
            if reference_digest != task["reference_sha256"]:
                raise ValueError(f"候选共用参考图已变更：{task['id']}")
            _check_input_size(source_bytes, reference_bytes, task["id"])
        jobs.append({**task, "source_path": str(path)})
    return jobs


def _run_path(batch_dir: Path, run_id: str) -> Path:
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError("运行 ID 无效")
    return Path(batch_dir) / "runs" / run_id


def create_run_snapshot(batch_dir: Path, selected_ids: list[str], model: str, background: str, scheduler: dict,
                        *, run_params=None, wire_by_id=None, retry_of=None) -> dict:
    if any(not isinstance(value, str) or not value.strip() for value in (model, background)):
        raise ValueError("请选择运行模型和背景")
    result = {"schema": 1, "run_id": uuid.uuid4().hex, "model": model, "background": background,
              "scheduler": _object(scheduler, "调度设置")}
    if run_params is not None:
        result["run_params"] = _object(run_params, "运行参数")
    if wire_by_id is not None:
        result["wire_by_id"] = _object(wire_by_id, "实际请求参数")
    if retry_of is not None:
        load_run_snapshot(batch_dir, retry_of)
        result["retry_of"] = retry_of
    candidate = load_candidate_snapshot(batch_dir)
    result["selected_ids"] = [row["id"] for row in _verify(candidate, selected_ids)]
    result["candidate_sha256"] = sha(canonical(candidate))
    _write(_run_path(batch_dir, result["run_id"]) / "run.json", result)
    return result


def load_run_snapshot(batch_dir: Path, run_id: str) -> dict:
    result = read_json(_checked(_run_path(batch_dir, run_id) / "run.json"))
    if not isinstance(result, dict) or result.get("schema") != 1 or result.get("run_id") != run_id:
        raise ValueError("运行快照格式无效")
    return result


def validate_run_sources(batch_dir: Path, run_id: str) -> list[dict]:
    """在提交前复核来源，按选中顺序返回包含 source_path 的任务。"""
    run = load_run_snapshot(batch_dir, run_id)
    candidate = load_candidate_snapshot(batch_dir)
    if run.get("candidate_sha256") != sha(canonical(candidate)):
        raise ValueError("候选快照与运行记录不一致")
    return _verify(candidate, run.get("selected_ids"))


def _artifact_identity(path: Path) -> tuple[dict, str]:
    def identity(info):
        return {"dev": info.st_dev, "ino": info.st_ino, "size": info.st_size,
                "mtime_ns": info.st_mtime_ns, "ctime_ns": info.st_ctime_ns,
                "links": info.st_nlink}

    info = _checked(path).stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
        raise ValueError(f"产物不是可验证的独立文件：{path}")
    expected = identity(info)
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as stream:
        if identity(os.fstat(stream.fileno())) != expected:
            raise ValueError(f"产物读取前已变化：{path}")
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        if identity(os.fstat(stream.fileno())) != expected or identity(_checked(path).stat()) != expected:
            raise ValueError(f"产物读取时已变化：{path}")
    return expected, digest.hexdigest()


def _records(batch_dir: Path) -> list[dict]:
    try:
        rows = read_json(_checked(batch_dir / "resources.json"))
    except FileNotFoundError:
        return []
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("资源登记格式无效")
    return rows


def _artifact_path(batch_dir: Path, kind: str, path: Path, source: dict) -> Path:
    if kind not in _LOCAL_KINDS:
        raise ValueError(f"未知产物类别：{kind}")
    run_id, task_id = source.get("run_id"), source.get("task_id")
    run = load_run_snapshot(batch_dir, run_id)
    if task_id not in run["selected_ids"]:
        raise ValueError("产物须关联该运行的候选任务")
    root = _run_path(batch_dir, run_id) / kind
    if not path.is_relative_to(root) or path == root:
        raise ValueError(f"产物必须位于本次运行的 {kind} 目录内")
    return _checked(path)


def record_artifact(batch_dir: Path, kind: str, path: Path, source: dict, *, owned_dirs=()) -> dict:
    """登记已写入的批次内产物；不创建产物目录。"""
    batch_dir = _checked(batch_dir)
    path = Path(path)
    if not path.is_absolute():
        path = batch_dir / _relative(path)
    elif ".." in path.parts:
        raise ValueError("产物路径不能包含上级导航")
    source = _object(source, "来源")
    with _registry_guard:
        path = _artifact_path(batch_dir, kind, path, source)
        identity, digest = _artifact_identity(path)
        relative = path.relative_to(batch_dir).as_posix()
        root = _run_path(batch_dir, source["run_id"]) / kind
        owned = {}
        for directory in owned_dirs:
            directory = _checked(Path(directory))
            if directory not in (root, root / source["task_id"]) or directory not in path.parents:
                raise ValueError("产物目录归属超出本次写入范围")
            info = directory.stat()
            if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
                raise ValueError("无法核对产物目录身份")
            owned[directory.relative_to(batch_dir).as_posix()] = [info.st_dev, info.st_ino, info.st_ctime_ns] if os.name == "nt" else [info.st_dev, info.st_ino]
        rows = _records(batch_dir)
        for row in rows:
            if row["relative"].casefold() == relative.casefold():
                if row["identity"] == identity and row["sha256"] == digest and row["source"] == source:
                    return row
                raise ValueError(f"同名产物与已有登记不符：{path}")
        row = {"id": uuid.uuid4().hex, "kind": kind, "relative": relative, "source": source,
               "identity": identity, "sha256": digest, "size": identity["size"]}
        if owned:
            row["owned_dirs"] = owned
        _write(batch_dir / "resources.json", [*rows, row], once=False)
        return row


def scan_resources(workspace: Path) -> dict:
    """统计指定批次的已登记文件；不搜索原图库或其他目录。"""
    workspace = _checked(workspace, missing_ok=True)
    items, by_kind, total = [], {}, 0
    with _registry_guard:
        for row in _records(workspace):
            path = workspace / _relative(row["relative"])
            try:
                path = _artifact_path(workspace, row["kind"], path, row["source"])
                current, digest = _artifact_identity(path)
                status = "present" if current == row["identity"] and digest == row["sha256"] else "replaced"
            except FileNotFoundError:
                status = "missing"
            except (OSError, ValueError):
                status = "unavailable"
            size = row["size"] if status == "present" else 0
            items.append({**row, "path": str(path), "status": status, "current_size": size})
            summary = by_kind.setdefault(row["kind"], {"count": 0, "bytes": 0})
            if status == "present":
                summary["count"] += 1
                summary["bytes"] += size
                total += size
    return {"workspace": str(workspace), "items": items, "by_kind": by_kind, "total_bytes": total}
