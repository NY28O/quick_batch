"""按请求记录配对并恢复一次桌面工作台运行中的图片。"""

from collections import defaultdict
import os
from pathlib import Path
import stat

from .compare import comparison_png
from .manifest import RESERVED, TASK_ID, canonical, read_json, sha
from .restore import RestoreDiagnostics, restore_image
from .runner import write_json
from .workbench import (_artifact_identity, _checked, _records, _relative, _run_path, _source, batch_operation,
                        load_candidate_snapshot, load_run_snapshot, record_artifact)


def _jobs(batch: Path, run_id: str):
    candidate = load_candidate_snapshot(batch)
    run = load_run_snapshot(batch, run_id)
    if run.get("candidate_sha256") != sha(canonical(candidate)):
        raise ValueError("候选快照与运行记录不一致")
    tasks = {row["id"]: row for row in candidate["selected"]}
    selected = run.get("selected_ids")
    if not isinstance(selected, list) or any(
        not isinstance(key, str) or not TASK_ID.fullmatch(key) or RESERVED.fullmatch(key)
        or key not in tasks for key in selected
    ):
        raise ValueError("无法配对本次运行的候选原图")
    return Path(candidate["source_dir"]), [tasks[key] for key in selected]


def _read_optional_json(path, default):
    try:
        return read_json(_checked(path))
    except FileNotFoundError:
        return default


def _is_file(path):
    try:
        return _checked(Path(path)).is_file()
    except (OSError, ValueError):
        return False


def _report(run):
    document = _read_optional_json(run / "restore-report.json", {"rows": []})
    if not isinstance(document, dict) or not isinstance(document.get("rows"), list):
        raise ValueError("恢复报告格式无效")
    if any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
           for row in document["rows"]):
        raise ValueError("恢复报告格式无效")
    return {row["id"]: row for row in document["rows"]}


def _registered_identity(path, artifact):
    try:
        info = _checked(path).stat()
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(info.st_mode) and artifact["identity"] == {
        "dev": info.st_dev, "ino": info.st_ino, "size": info.st_size, "mtime_ns": info.st_mtime_ns,
        "ctime_ns": info.st_ctime_ns, "links": info.st_nlink,
    }


def _failure(row, message, status="anomaly"):
    return {**row, "status": status, "restored_path": None,
            "diagnostics": RestoreDiagnostics(issues=(message,)).as_dict()}


def _rows(batch, run_id, jobs, records, report):
    run = _run_path(batch, run_id)
    by_task = defaultdict(list)
    restorations = {}
    for artifact in records:
        source = artifact.get("source", {})
        if source.get("run_id") == run_id:
            if artifact.get("kind") == "raw":
                by_task[source.get("task_id")].append(artifact)
            elif artifact.get("kind") == "restore":
                path = batch / _relative(artifact["relative"])
                restorations[(source.get("task_id"), source.get("raw_id"), str(path))] = artifact
    rows = []
    for task in jobs:
        key = task["id"]
        label = Path(task["path"]).name
        base = {"task_id": key, "source_name": label, "restored_path": None, "diagnostics": None}
        if not by_task[key]:
            rows.append(_failure({**base, "id": f"missing:{key}", "selected": False, "raw_path": None},
                                 "没有登记的模型回图", "missing"))
        for artifact in by_task[key]:
            artifact_id = artifact["id"]
            raw = batch / _relative(artifact["relative"])
            present = raw.is_relative_to(run / "raw" / key) and _is_file(raw)
            row = {**base, "id": artifact_id, "raw_path": str(raw), "selected": present, "status": "ready"}
            if previous := report.get(artifact_id):
                previous = {name: previous.get(name) for name in ("status", "restored_path", "diagnostics")}
                filename = previous["restored_path"]
                if isinstance(filename, str):
                    path = Path(filename)
                    artifact = restorations.get((key, artifact_id, filename))
                    if (artifact is None or not path.is_relative_to(run / "restore" / key)
                            or not _registered_identity(path, artifact)):
                        previous.update(status="ready", restored_path=None, diagnostics=None)
                row.update(previous)
            if not present:
                restored_path = row["restored_path"]
                row = _failure(row, "模型回图已缺失或无法读取", "missing")
                row["restored_path"] = restored_path
            rows.append(row)
    return rows


def list_run_images(batch_dir: Path, run_id: str) -> list[dict]:
    """列出本次运行的所有回图和缺项，不创建目录。"""
    batch = _checked(batch_dir)
    _, jobs = _jobs(batch, run_id)
    return _rows(batch, run_id, jobs, _records(batch), _report(_run_path(batch, run_id)))


def _select(rows, selected_ids):
    if selected_ids is None:
        return [row for row in rows if row["selected"]]
    if (not isinstance(selected_ids, (list, tuple, set)) or any(not isinstance(x, str) for x in selected_ids)
            or len(selected_ids) != len(set(selected_ids))):
        raise ValueError("恢复选择必须是一组不同的图片 ID")
    selected = set(selected_ids)
    if selected.difference(row["id"] for row in rows):
        raise ValueError("部分图片不属于本次运行")
    return [row for row in rows if row["id"] in selected]


def _verified_source(root, job):
    _, payload = _source(root, job)
    if sha(payload) != job.get("sha256"):
        raise ValueError("原图与候选快照中的校验值不一致")
    return payload


def _verified_raw(run, row, artifact):
    key, path = row["task_id"], _checked(Path(row["raw_path"]))
    state = _read_optional_json(run / "requests" / (key + ".json"), {})
    if not isinstance(state, dict) or state.get("id") != key:
        raise ValueError("找不到对应的请求记录")
    outputs = state.get("outputs", [])
    relative = path.relative_to(run).as_posix()
    if not isinstance(outputs, list) or not any(
        isinstance(output, dict) and output.get("path") == relative
        and output.get("sha256") == artifact["sha256"] for output in outputs
    ):
        raise ValueError("模型回图与对应请求记录不匹配")
    if not path.is_relative_to(run / "raw" / key) or not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("模型回图路径不属于本次任务")
    payload = path.read_bytes()
    if sha(payload) != artifact["sha256"]:
        raise ValueError("模型回图与请求记录中的校验值不一致")
    return payload


def _tracked_file(batch, run, row, payload, kind, records, *, dark=False):
    raw = Path(row["raw_path"]) if row["raw_path"] else None
    task_id = row["task_id"]
    base = (raw.stem if raw else "缺项") + ("-深色" if dark else "")
    destination = run / kind / task_id
    source = {"run_id": run.name, "task_id": task_id, "raw_id": row["id"]}
    used = {item["relative"].casefold(): item for item in records}
    index, digest = 1, sha(payload)
    while True:
        filename = f"{base}.png" if index == 1 else f"{base}__{index}.png"
        path = _checked(destination / filename, missing_ok=True)
        previous = used.get(path.relative_to(batch).as_posix().casefold())
        if previous is None and not path.exists():
            break
        if previous is not None and previous["source"] == source and previous["sha256"] == digest:
            if _registered_identity(path, previous) and _artifact_identity(path)[1] == digest:
                return path
        index += 1
    made = []
    file_id = None
    try:
        for directory in (destination.parent, destination):
            try:
                directory.mkdir()
                made.append(directory)
            except FileExistsError:
                if not _checked(directory).is_dir():
                    raise
        with _checked(path, missing_ok=True).open("xb") as stream:
            info = os.fstat(stream.fileno())
            file_id = info.st_dev, info.st_ino
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        records.append(record_artifact(batch, kind, path, source))
    except (OSError, ValueError):
        try:
            info = _checked(path).stat()
            if file_id == (info.st_dev, info.st_ino):
                path.unlink()
        except (OSError, ValueError):
            pass
        for directory in reversed(made):
            try:
                _checked(directory).rmdir()
            except (OSError, ValueError):
                pass
        raise
    return path


def restore_run(batch_dir: Path, run_id: str, selected_ids=None, stop_event=None) -> list[dict]:
    """默认恢复本次运行所有可用回图，逐图返回并保存技术结果。"""
    batch = _checked(batch_dir)
    run = _run_path(batch, run_id)
    with batch_operation(batch):
        root, jobs = _jobs(batch, run_id)
        tasks = {task["id"]: task for task in jobs}
        records, report = _records(batch), _report(run)
        artifacts = {record["id"]: record for record in records}
        chosen = _select(_rows(batch, run_id, jobs, records, report), selected_ids)
        done = []
        for row in chosen:
            if stop_event is not None and stop_event.is_set():
                break
            if not row["selected"]:
                done.append(row)
                continue
            try:
                source = _verified_source(root, tasks[row["task_id"]])
                raw = _verified_raw(run, row, artifacts[row["id"]])
                restored = restore_image(source, raw)
                path = (_tracked_file(batch, run, row, restored.png, "restore", records)
                        if restored.png is not None else None)
                result = {**row, "status": "passed" if restored.diagnostics.passed else "anomaly",
                          "restored_path": str(path) if path else None,
                          "diagnostics": restored.diagnostics.as_dict()}
            except (OSError, ValueError) as exc:
                result = _failure(row, str(exc))
            report[row["id"]] = result
            done.append(result)
        if any(row["selected"] for row in done):
            write_json(_checked(run / "restore-report.json", missing_ok=True),
                       {"run_id": run_id, "rows": list(report.values())})
        return done


def compare_run(batch_dir: Path, run_id: str, selected_ids, stop_event=None, *, dark=False) -> list[dict]:
    """为明确选择的回图生成对照；缺失文件显示在对应一列。"""
    if selected_ids is None:
        raise ValueError("请先选择要生成对照的图片")
    batch = _checked(batch_dir)
    run = _run_path(batch, run_id)
    with batch_operation(batch):
        root, jobs = _jobs(batch, run_id)
        tasks = {task["id"]: task for task in jobs}
        records = _records(batch)
        artifacts = {record["id"]: record for record in records}

        def optional(action):
            try:
                return action()
            except (OSError, ValueError):
                return None

        compared = []
        for row in _select(_rows(batch, run_id, jobs, records, _report(run)), selected_ids):
            if stop_event is not None and stop_event.is_set():
                break
            source = optional(lambda: _verified_source(root, tasks[row["task_id"]]))
            raw = optional(lambda: _verified_raw(run, row, artifacts[row["id"]])) if row["selected"] else None
            restored = optional(lambda: _checked(Path(row["restored_path"])).read_bytes()) if row["restored_path"] else None
            try:
                payload = comparison_png(source, raw, restored, label=row["source_name"], dark=dark)
                path = _tracked_file(batch, run, row, payload, "compare", records, dark=dark)
                compared.append({"id": row["id"], "comparison_path": str(path)})
            except (OSError, ValueError) as exc:
                compared.append({"id": row["id"], "comparison_path": None, "issue": str(exc)})
        return compared
