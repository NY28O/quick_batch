"""按请求记录配对并恢复一次桌面工作台运行中的图片。"""

from collections import defaultdict
from io import BytesIO
import json
import os
from pathlib import Path
import stat

from PIL import Image

from .compare import comparison_png
from .manifest import RESERVED, TASK_ID, canonical, read_json, sha
from .restore import RestoreDiagnostics, detect_image, restore_image
from .runner import expected_image_count, write_json
from .workbench import (_artifact_identity, _checked, _records, _relative, _run_path, _source, batch_operation,
                        list_workbench_runs, load_candidate_snapshot, load_run_snapshot, record_artifact)


_DETECTION_VERSION = 1  # 检测规则或恢复算法变化时递增，旧结果将在下次检测时重算。


def _jobs(batch: Path, run_id: str, *, candidate=None, run=None):
    if candidate is None:
        candidate = load_candidate_snapshot(batch)
    if run is None:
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
    source_dir = candidate.get("source_dir")
    return Path(source_dir) if source_dir else None, [tasks[key] for key in selected]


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


def _read_restore_report(run, report_errors=None):
    try:
        return _report(run)
    except (OSError, ValueError) as exc:
        if report_errors is not None:
            report_errors.append(f"{run.name}：恢复报告无法读取（{exc}）")
        return {}


def _detection_report(batch):
    try:
        document = _read_optional_json(batch / "detection-report.json", {})
    except (OSError, ValueError):
        return {}
    if not isinstance(document, dict) or document.get("version") != _DETECTION_VERSION:
        return {}
    rows = document.get("rows")
    if not isinstance(rows, list):
        return {}
    return {(row["run_id"], row["id"]): row for row in rows
            if isinstance(row, dict) and isinstance(row.get("run_id"), str)
            and isinstance(row.get("id"), str) and isinstance(row.get("diagnostics"), dict)}


def _write_detection_report(batch, rows):
    write_json(_checked(batch / "detection-report.json", missing_ok=True),
               {"version": _DETECTION_VERSION, "rows": list(rows.values())})


def _with_detection(row, report, *, raw_records=None):
    stored = report.get((row["run_id"], row["id"]))
    if row["status"] == "missing":
        status, diagnostics = "missing", row["diagnostics"]
    elif not stored or stored.get("status") not in ("passed", "anomaly", "no_alignment"):
        status, diagnostics = "pending", None
    elif (stored["status"] in ("passed", "no_alignment") and raw_records is not None
          and _file_identity(Path(row["raw_path"])) != stored.get(
              "raw_identity", raw_records[row["id"]]["identity"])):
        status, diagnostics = "pending", None
    else:
        status, diagnostics = stored["status"], stored["diagnostics"]
    return {**row, "detection_status": status, "detection_diagnostics": diagnostics}


def _file_identity(path):
    try:
        info = _checked(path).stat()
    except (OSError, ValueError):
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return {
        "dev": info.st_dev, "ino": info.st_ino, "size": info.st_size, "mtime_ns": info.st_mtime_ns,
        "ctime_ns": info.st_ctime_ns, "links": info.st_nlink,
    }


def _registered_identity(path, artifact):
    return _file_identity(path) == artifact["identity"]


def _failure(row, message, status="anomaly"):
    return {**row, "status": status, "restored_path": None,
            "diagnostics": RestoreDiagnostics(issues=(message,)).as_dict()}


def _task_details(task):
    path = task.get("path")
    return {"source_name": task.get("name") or (Path(path).name if path else task["id"]),
            "group_kind": task.get("group_kind", "edit"), "group_name": task.get("group_name"),
            "needs_alignment": bool(path) and task.get("group_kind") != "text"}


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
        base = {"run_id": run_id, "task_id": key, **_task_details(task), "restored_path": None,
                "diagnostics": None}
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
    detected = _detection_report(batch)
    records = _records(batch)
    raw_records = {row["id"]: row for row in records if row["kind"] == "raw"}
    return [_with_detection(row, detected, raw_records=raw_records)
            for row in _rows(batch, run_id, jobs, records, _read_restore_report(_run_path(batch, run_id)))]


def _retry_parent(run):
    if "retry_of" in run:
        return run["retry_of"]
    scheduler = run.get("scheduler")
    return scheduler.get("source_run_id") if isinstance(scheduler, dict) else None


def _chain_root(run_id, snapshots):
    current, seen = run_id, {run_id}
    while True:
        parent = _retry_parent(snapshots[current])
        if not isinstance(parent, str) or parent not in snapshots:
            return current
        if parent in seen:
            return run_id
        current = parent
        seen.add(current)


def _task_expected(run, task):
    if task.get("group_kind") in ("shared", "text"):
        return 1
    wire, params = run.get("wire_by_id"), run.get("run_params")
    task_wire = wire.get(task["id"]) if isinstance(wire, dict) else None
    if isinstance(task_wire, dict):
        count = expected_image_count(task_wire)
    else:
        fallback = task.get("params")
        count = expected_image_count({**(fallback if isinstance(fallback, dict) else {}),
                                      **(params if isinstance(params, dict) else {})})
    return count if type(count) is int and count > 0 else 1


def list_batch_image_groups(batch_dir: Path, run_ids=None, stop_event=None, *, on_verify=None) -> dict:
    """按重跑链和任务归组；仅用通过文件及请求核对的回图补齐缺口。"""
    batch = _checked(batch_dir)
    candidate = load_candidate_snapshot(batch)
    snapshots = {run["run_id"]: run for run in list_workbench_runs(batch)}
    selected_runs = list(snapshots) if run_ids is None else list(dict.fromkeys(run_ids))
    records, detected = _records(batch), _detection_report(batch)
    raw_records = {row["id"]: row for row in records if row["kind"] == "raw"}
    restored_records = {str(batch / _relative(row["relative"])): row for row in records if row["kind"] == "restore"}
    groups, errors = {}, []

    def stopped():
        return stop_event is not None and stop_event.is_set()

    jobs_by_run = []
    for run_id in selected_runs:
        if stopped():
            break
        try:
            run = _run_path(batch, run_id)
            snapshot = snapshots.get(run_id)
            _, jobs = _jobs(batch, run_id, candidate=candidate, run=snapshot)
            chain_id = _chain_root(run_id, snapshots) if snapshot else run_id
            tasks = {task["id"]: task for task in jobs}
            rows = _rows(batch, run_id, jobs, records, _read_restore_report(run))
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors.append(f"{run_id}：无法读取运行（{exc}）")
            continue
        jobs_by_run.append((run_id, run, snapshot, chain_id, tasks, rows))

    total = sum(bool(row.get("raw_path") or row.get("restored_path"))
                for _, _, _, _, _, rows in jobs_by_run for row in rows)
    verified = 0
    if on_verify is not None:
        on_verify(verified, total)

    for run_id, run, snapshot, chain_id, tasks, rows in jobs_by_run:
        for row in rows:
            if stopped():
                break
            task_id = row["task_id"]
            group = groups.get((chain_id, task_id))
            if group is None:
                task = tasks[task_id]
                root = snapshots.get(chain_id, {})
                expected_from = root if task_id in root.get("selected_ids", ()) else snapshot or {}
                group = {"chain_id": chain_id, "task_id": task_id, **_task_details(task),
                         "expected": _task_expected(expected_from, task), "run_ids": [],
                         "valid": [], "history": []}
                groups[(chain_id, task_id)] = group
            if run_id not in group["run_ids"]:
                group["run_ids"].append(run_id)
            checked = _with_detection(row, detected, raw_records=raw_records)
            valid = False
            if row["selected"]:
                try:
                    _decode_image(_verified_raw(run, row, raw_records[row["id"]]))
                except (OSError, ValueError) as exc:
                    checked = _failure({**checked, "selected": False}, str(exc), "missing")
                    checked.update(detection_status="missing", detection_diagnostics=checked["diagnostics"],
                                   restored_path=row["restored_path"])
                else:
                    group["valid"].append(checked)
                    valid = True
            if not valid and (path := checked["restored_path"]):
                try:
                    restored_file = _checked(Path(path))
                    registered = restored_records.get(path)
                    if registered is None or _artifact_identity(restored_file) != (
                            registered["identity"], registered["sha256"]):
                        raise ValueError("恢复稿与登记不符")
                except (OSError, ValueError, KeyError):
                    checked = {**checked, "restored_path": None}
            if not valid:
                group["history"].append(checked)
            if row.get("raw_path") or row.get("restored_path"):
                verified += 1
                if on_verify is not None and (verified == total or verified % 4 == 0):
                    on_verify(verified, total)
    for group in groups.values():
        group["gap"] = max(0, group["expected"] - len(group["valid"]))
    return {"groups": list(groups.values()), "errors": errors}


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


def _decode_image(raw):
    try:
        with Image.open(BytesIO(raw)) as image:
            image.load()
            return image.size
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("模型回图文件无效或无法解码") from exc


def detect_batch(batch_dir: Path, stop_event=None) -> dict:
    """检测当前批次各次运行的回图，只保存去重的检测报告。"""
    batch = _checked(batch_dir)
    with batch_operation(batch):
        previous = _detection_report(batch)
        records = _records(batch)
        artifacts = {row["id"]: row for row in records}
        done, report, reused, errors = [], {}, 0, []

        def stopped():
            return stop_event is not None and stop_event.is_set()

        run_ids = dict.fromkeys(snapshot["run_id"] for snapshot in list_workbench_runs(batch))
        # 运行快照损坏时，正常的运行列表会略过它；有登记回图的运行仍需报告错误。
        for record in records:
            run_id = record.get("source", {}).get("run_id")
            if record.get("kind") == "raw" and isinstance(run_id, str):
                run_ids.setdefault(run_id)
        for run_id in run_ids:
            if stopped():
                break
            try:
                run = _run_path(batch, run_id)
                root, jobs = _jobs(batch, run_id)
                rows = _rows(batch, run_id, jobs, records, _read_restore_report(run, errors))
            except (OSError, ValueError, TypeError, KeyError) as exc:
                errors.append(f"{run_id}：无法检测运行（{exc}）")
                report.update((key, row) for key, row in previous.items() if key[0] == run_id)
                continue
            tasks = {task["id"]: task for task in jobs}
            for row in rows:
                if stopped():
                    break
                # 未收到的回图由运行列表展示，报告只登记实际曾存在的回图。
                if row["raw_path"] is None:
                    continue
                key = run_id, row["id"]
                inputs = None
                raw_identity = None
                if not row["selected"]:
                    outcome, diagnostics = "missing", row["diagnostics"]
                else:
                    try:
                        task, artifact = tasks[row["task_id"]], artifacts[row["id"]]
                        source = _verified_source(root, task) if row["needs_alignment"] else None
                        raw_path = Path(row["raw_path"])
                        raw_identity = _file_identity(raw_path)
                        raw = _verified_raw(run, row, artifact)
                        if raw_identity is None or _file_identity(raw_path) != raw_identity:
                            raise ValueError("检测期间模型回图文件已变化")
                        inputs = {"source_sha256": task["sha256"], "raw_sha256": artifact["sha256"]}
                        cached = previous.get(key)
                        if (cached and cached.get("inputs") == inputs
                                and cached.get("status") in ("passed", "anomaly", "no_alignment")):
                            outcome, diagnostics = cached["status"], cached["diagnostics"]
                            reused += 1
                        elif source is None:
                            outcome = "no_alignment"
                            diagnostics = RestoreDiagnostics(passed=True, raw_size=_decode_image(raw)).as_dict()
                        else:
                            result = detect_image(source, raw)
                            outcome = "passed" if result.passed else "anomaly"
                            diagnostics = result.as_dict()
                    except (OSError, ValueError) as exc:
                        outcome = "anomaly"
                        diagnostics = RestoreDiagnostics(issues=(str(exc),)).as_dict()
                report[key] = {name: row[name] for name in
                               ("run_id", "id", "task_id", "source_name", "raw_path", "restored_path")}
                report[key].update(inputs=inputs, status=outcome, diagnostics=json.loads(canonical(diagnostics)))
                if outcome in ("passed", "no_alignment"):
                    report[key]["raw_identity"] = raw_identity
                done.append(_with_detection(row, report))
        if stopped():
            report = {**previous, **report}
        if canonical(list(report.values())) != canonical(list(previous.values())):
            _write_detection_report(batch, report)
        return {"rows": done, "reused": reused, "errors": errors}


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


def restore_run(batch_dir: Path, run_id: str, selected_ids=None, stop_event=None, *, on_progress=None) -> list[dict]:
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
                if on_progress is not None:
                    on_progress(row)
                continue
            try:
                raw = _verified_raw(run, row, artifacts[row["id"]])
                if row["needs_alignment"]:
                    source = _verified_source(root, tasks[row["task_id"]])
                    restored = restore_image(source, raw)
                    path = (_tracked_file(batch, run, row, restored.png, "restore", records)
                            if restored.png is not None else None)
                    result = {**row, "status": "passed" if restored.diagnostics.passed else "anomaly",
                              "restored_path": str(path) if path else None,
                              "diagnostics": restored.diagnostics.as_dict()}
                else:
                    result = {**row, "status": "no_alignment",
                              "diagnostics": RestoreDiagnostics(passed=True, raw_size=_decode_image(raw)).as_dict()}
            except (OSError, ValueError) as exc:
                result = _failure(row, str(exc))
            report[row["id"]] = result
            done.append(result)
            if on_progress is not None:
                on_progress(result)
        if any(row["selected"] for row in done):
            write_json(_checked(run / "restore-report.json", missing_ok=True),
                       {"run_id": run_id, "rows": list(report.values())})
            detected = _detection_report(batch)
            changed = False
            for row in done:
                entry = detected.get((run_id, row["id"]))
                if entry and entry.get("restored_path") != row["restored_path"]:
                    entry["restored_path"] = row["restored_path"]
                    changed = True
            if changed:
                _write_detection_report(batch, detected)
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
            source = optional(lambda: _verified_source(root, tasks[row["task_id"]])) if row["needs_alignment"] else None
            raw = optional(lambda: _verified_raw(run, row, artifacts[row["id"]])) if row["selected"] else None
            restored = optional(lambda: _checked(Path(row["restored_path"])).read_bytes()) if row["restored_path"] else None
            try:
                payload = comparison_png(source, raw, restored, label=row["source_name"], dark=dark)
                path = _tracked_file(batch, run, row, payload, "compare", records, dark=dark)
                compared.append({"id": row["id"], "comparison_path": str(path)})
            except (OSError, ValueError) as exc:
                compared.append({"id": row["id"], "comparison_path": None, "issue": str(exc)})
        return compared
