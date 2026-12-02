"""本地核查待核查任务，以及经确认后创建独立重跑。"""

from __future__ import annotations

import io
import json
from pathlib import Path
import re
import time

from PIL import Image

from .manifest import canonical, read_json, read_source, sha, valid_int
from .runner import VALID_STATES, expected_image_count
from .submission import WorkbenchRun, _task, execute_run, preview_run
from .workbench import (
    _RUN_ID, _artifact_identity, _checked, _records, _verify, batch_operation,
    load_candidate_snapshot, load_run_snapshot,
)


_REVIEWABLE = {"uncertain", "sending"}
_OUTPUT_NAME = re.compile(r"(?P<ordinal>[0-9]{3})\.(?P<ext>png|jpg|webp)\Z")
_FORMAT = {"png": "PNG", "jpg": "JPEG", "webp": "WEBP"}
REVIEW_REASONS = {
    "complete_output": "已核实全部本地回图",
    "incomplete_output": "有效本地回图不足，仍需核查网关结果",
    "invalid_output_record": "请求记录与回图登记不一致",
    "invalid_output_path": "回图路径或任务归属不符",
    "invalid_output_image": "回图不可解码，或格式与扩展名、请求参数不符",
    "output_identity_mismatch": "本地回图缺失、已被替换或校验值不符",
    "unregistered_output": "回图没有对应的请求产物登记",
    "source_unverified": "原图缺失、已变更或与原请求不匹配",
    "output_count_conflict": "回图数量、序号或请求记录不一致",
    "response_conflict": "请求记录的 HTTP 状态与本地回图不一致",
    "completion_unverified": "已找到足量回图，但缺少响应完成记录",
}
RETRY_WARNING = "原请求可能已被网关受理并计费；重跑会发送新请求并可能重复计费。"


def _context(batch_dir, run_id):
    batch = WorkbenchRun(batch_dir, run_id)
    run = load_run_snapshot(batch_dir, run_id)
    candidate = load_candidate_snapshot(batch_dir)
    plan = batch.load()
    tasks = {task["id"]: task for task in plan["requests"]}
    candidates = {row["id"]: row for row in candidate["selected"]}
    if (run.get("candidate_sha256") != sha(canonical(candidate)) or list(tasks) != run["selected_ids"]
            or len(tasks) != len(plan["requests"]) or not tasks
            or plan["endpoint"] != run["scheduler"]["endpoint"]
            or plan["concurrency"] != run["scheduler"]["user_limit"]):
        raise ValueError("候选快照与来源运行不一致")
    wire_by_id = run.get("wire_by_id")
    if wire_by_id is not None and (not isinstance(wire_by_id, dict) or set(wire_by_id) != set(tasks)
                                   or any(not isinstance(wire, dict) for wire in wire_by_id.values())):
        raise ValueError("原运行实际请求参数不完整")
    for task_id, task in tasks.items():
        if (task_id not in candidates
                or task != _task(candidate, candidates[task_id], run["model"], run["background"],
                                 run.get("run_params"),
                                 wire_params=None if wire_by_id is None else wire_by_id[task_id])):
            raise ValueError("任务参数或原图身份与来源运行不一致")
    return batch, run, candidate, tasks


def _chosen(ids, tasks):
    if (not isinstance(ids, list) or not ids
            or any(not isinstance(task_id, str) or task_id not in tasks for task_id in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("请明确选择该运行中的待核查任务，且任务不可重复")
    return ids


def _state(batch, task):
    path = _checked(batch.states / (task["id"] + ".json"), missing_ok=True)
    try:
        state = read_json(path)
    except FileNotFoundError:
        return {"id": task["id"], "state": "uncertain", "reason": "state_record_missing"}
    if (not isinstance(state, dict) or state.get("id") != task["id"]
            or state.get("state") not in VALID_STATES):
        raise ValueError("请求状态记录不匹配")
    return state


def _registry_by_task(batch_dir, run_id):
    grouped = {}
    for row in _records(batch_dir):
        source = row.get("source")
        if (row.get("kind") == "raw" and isinstance(source, dict) and source.get("run_id") == run_id
                and isinstance(source.get("task_id"), str)):
            grouped.setdefault(source["task_id"], []).append(row)
    return grouped


def _completed_response_records(run_folder):
    """取每项最新派发的完整终态行。无法核对的日志不能证明响应完整。"""
    latest, in_progress, completed = {}, {}, {}
    try:
        path = _checked(run_folder / "timing-events.jsonl")
        with path.open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                event = json.loads(line)
                attempt, session = event.get("attempt"), event.get("session")
                if not isinstance(attempt, str) or not isinstance(session, str):
                    continue
                key = (session, attempt)
                if event.get("event") == "dispatched" and isinstance(event.get("task_id"), str):
                    task_id = event["task_id"]
                    latest[task_id] = key
                    in_progress[key] = task_id
                    completed.pop(task_id, None)
                elif event.get("event") == "result" and key in in_progress:
                    task_id = in_progress.pop(key)
                    if latest.get(task_id) == key and event.get("state") == "done":
                        completed[task_id] = event
    except (OSError, ValueError, TypeError, AttributeError):
        return {}
    return completed


def _image_ok(data, extension, output_format):
    if output_format is not None:
        requested = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "webp": "WEBP"}.get(str(output_format).lower())
        if requested is not None and requested != _FORMAT[extension]:
            return False
    try:
        with Image.open(io.BytesIO(data), formats=[_FORMAT[extension]]) as image:
            image.verify()
        with Image.open(io.BytesIO(data), formats=[_FORMAT[extension]]) as image:
            if getattr(image, "n_frames", 1) != 1:
                return False
            image.load()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False
    return True


def _local_outputs(batch, task, state, registered, completed):
    expected = expected_image_count(task["params"])
    if not valid_int(expected, 1, 10):
        return expected, [], "output_count_conflict"
    count_conflict = (("expected_images" in state and not valid_int(state["expected_images"], expected, expected))
                      or ("saved_images" in state and not valid_int(state["saved_images"], 0, expected))
                      or bool(state.get("invalid_output_indices")))

    task_id = task["id"]
    prefix = f"raw/{task_id}/"
    valid = {}
    recorded = {}
    problem = None
    for row in registered:
        relative = row.get("relative")
        run_prefix = f"runs/{batch.run_id}/{prefix}"
        if not isinstance(relative, str) or not relative.startswith(run_prefix):
            problem = "invalid_output_path"
            continue
        filename = relative[len(run_prefix):]
        match = _OUTPUT_NAME.fullmatch(filename)
        if not match:
            problem = "invalid_output_path"
            continue
        ordinal = int(match["ordinal"])
        if not 1 <= ordinal <= expected or ordinal in recorded:
            problem = "output_count_conflict"
            continue
        path = batch.folder / prefix / filename
        digest = row.get("sha256")
        recorded[ordinal] = {"path": prefix + filename, "sha256": digest}
        try:
            identity, actual = _artifact_identity(path)
            data = read_source(_checked(path))
            if identity != row.get("identity") or actual != digest or sha(data) != digest:
                raise ValueError("产物校验不符")
        except (OSError, ValueError, TypeError):
            problem = "output_identity_mismatch"
            continue
        if not _image_ok(data, match["ext"], task["params"].get("output_format")):
            problem = "invalid_output_image"
            continue
        valid[ordinal] = recorded[ordinal]

    explicit = state.get("outputs", [])
    if not isinstance(explicit, list) or any(not isinstance(item, dict) for item in explicit):
        problem = "invalid_output_record"
    else:
        seen = set()
        for item in explicit:
            relative = item.get("path")
            name = relative[len(prefix):] if isinstance(relative, str) and relative.startswith(prefix) else ""
            match = _OUTPUT_NAME.fullmatch(name)
            if not match:
                problem = "invalid_output_path"
                continue
            ordinal = int(match["ordinal"])
            if not 1 <= ordinal <= expected or ordinal in seen:
                problem = "output_count_conflict"
            elif ordinal not in recorded:
                problem = "unregistered_output"
            elif item["path"] != recorded[ordinal]["path"] or item.get("sha256") != recorded[ordinal]["sha256"]:
                problem = "invalid_output_record"
            seen.add(ordinal)

    status = state.get("http_status")
    if status is not None and not valid_int(status, 200, 299):
        problem = "response_conflict"
    elif count_conflict:
        problem = "output_count_conflict"
    elif problem is None:
        if len(valid) != expected:
            problem = "incomplete_output"
        elif not any(valid_int(record.get("expected_images"), expected, expected)
                     and valid_int(record.get("saved_images"), expected, expected)
                     for record in (state, completed or {})):
            problem = "completion_unverified"
    return expected, [valid[index] for index in sorted(valid)], problem


def review_uncertain(batch_dir, run_id, selected_ids=None):
    """只核查已持久化资料。待核查但不完整时保留原请求和产物。"""
    batch_dir = _checked(Path(batch_dir))
    with batch_operation(batch_dir):
        batch, _, candidate, tasks = _context(batch_dir, run_id)
        chosen = list(tasks) if selected_ids is None else _chosen(selected_ids, tasks)
        registered = _registry_by_task(batch_dir, run_id)
        completed = _completed_response_records(batch.folder)
        rows = []
        for task_id in chosen:
            task = tasks[task_id]
            state = _state(batch, task)
            if state["state"] not in _REVIEWABLE:
                continue
            expected, valid, reason = _local_outputs(batch, task, state, registered.get(task_id, []),
                                                      completed.get(task_id))
            if reason is None:
                try:
                    _verify(candidate, [task_id])
                except (OSError, ValueError):
                    reason = "source_unverified"
            promoted = reason is None
            review_reason = reason or "complete_output"
            if promoted:
                details = {key: value for key, value in state.items() if key not in
                           {"id", "state", "updated_at", "reason", "expected_images", "saved_images", "outputs"}}
                details.update(expected_images=expected, saved_images=len(valid), outputs=valid, local_review={
                    "previous_state": state["state"], "previous_reason": state.get("reason"),
                    "previous_updated_at": state.get("updated_at"), "review_reason": review_reason,
                    "reviewed_at": round(time.time(), 3),
                })
                batch.set(task, "done", **details)
            rows.append({
                "id": task_id, "state": "done" if promoted else "uncertain",
                "review_reason": review_reason, "message": REVIEW_REASONS[review_reason],
                "expected_images": expected, "valid_images": len(valid), "previous_reason": state.get("reason"),
            })
        promoted = sum(row["state"] == "done" for row in rows)
        return {"run_id": run_id, "rows": rows, "promoted": promoted, "remaining": len(rows) - promoted}


def _initialized_runs(batch_dir, source_run_id):
    runs = _checked(batch_dir / "runs")
    for folder in runs.iterdir():
        if folder.name == source_run_id or not _RUN_ID.fullmatch(folder.name):
            continue
        try:
            folder = _checked(folder)
            snapshot = _checked(folder / "snapshot.json", missing_ok=True)
            try:
                snapshot.stat()
            except FileNotFoundError:
                # 初始化先写请求的 pending 记录、再写 snapshot，之后才调用调度。
                if any(_checked(folder / name, missing_ok=True).exists()
                       for name in ("raw", "scheduler.json", "performance.json", "timing-events.jsonl")):
                    raise ValueError("缺少已派发运行的快照")
                requests = _checked(folder / "requests", missing_ok=True)
                if requests.exists():
                    for path in requests.glob("*.json"):
                        if read_json(_checked(path)).get("state") != "pending":
                            raise ValueError("请求已有执行记录")
                continue
            child = load_run_snapshot(batch_dir, folder.name)
            if not isinstance(child.get("scheduler"), dict) or not isinstance(child.get("selected_ids"), list):
                raise ValueError("运行关联记录无效")
            if child["scheduler"].get("source_run_id") == source_run_id:
                plan = WorkbenchRun(batch_dir, folder.name).load()
                if [task["id"] for task in plan["requests"]] != child["selected_ids"]:
                    raise ValueError("运行的任务记录不一致")
            yield child
        except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
            raise ValueError(f"无法核对重跑运行历史：{folder.name[:8]}") from exc


def _validate_source_retry(batch_dir, source_run_id, selected_ids, endpoint):
    batch, run, candidate, tasks = _context(batch_dir, source_run_id)
    selected = _chosen(selected_ids, tasks)
    if endpoint != run["scheduler"]["endpoint"]:
        raise ValueError("重跑须使用来源运行的网关地址")
    for child in _initialized_runs(batch_dir, source_run_id):
        if child.get("scheduler", {}).get("source_run_id") == source_run_id:
            overlap = [task_id for task_id in selected if task_id in child["selected_ids"]]
            if overlap:
                raise ValueError(f"任务 {', '.join(overlap)} 已经创建重跑，请选择已有运行 {child['run_id'][:8]}")
    _verify(candidate, selected)
    registered = _registry_by_task(batch_dir, source_run_id)
    completed = _completed_response_records(batch.folder)
    for task_id in selected:
        item = tasks[task_id]
        state = _state(batch, item)
        if state["state"] not in _REVIEWABLE:
            raise ValueError(f"{task_id} 不再是待核查任务")
        _, _, reason = _local_outputs(batch, item, state, registered.get(task_id, []), completed.get(task_id))
        if reason is None:
            raise ValueError(f"{task_id} 已在本地保存完整结果，请先执行检测")
    return run


def preview_uncertain_retry(batch_dir, run_id, selected_ids, gateway):
    """检查选中的待核查任务并获取最新网关能力，不发改图请求。"""
    batch_dir = _checked(Path(batch_dir))
    with batch_operation(batch_dir):
        run = _validate_source_retry(batch_dir, run_id, selected_ids, gateway.endpoint)
        catalog = gateway.discover()
        preview = preview_run(batch_dir, selected_ids, gateway.endpoint, catalog,
                              run["model"], run["background"], run["scheduler"]["user_limit"],
                              run_params=run.get("run_params"), frozen_wire_by_id=run.get("wire_by_id"))
    return {**preview, "source_run_id": run_id, "retry_warning": RETRY_WARNING}


def validate_retry_launch(batch_dir, source_run_id, preview):
    """由 execute_run 在创建运行前、持有批次锁时调用。"""
    run = _validate_source_retry(batch_dir, source_run_id, preview["selected_ids"], preview["endpoint"])
    if (preview["model"] != run["model"] or preview["background"] != run["background"]
            or preview.get("run_params") != run.get("run_params")
            or preview["user_limit"] != run["scheduler"]["user_limit"]
            or preview["candidate_sha256"] != run["candidate_sha256"]):
        raise ValueError("重跑设置已变更，请重新预检")
    return run.get("wire_by_id")


def execute_uncertain_retry(batch_dir, preview, gateway, *, stop_event=None, on_event=None):
    """提交已确认的重跑。原运行、原状态和原请求记录保持不变。"""
    source_run_id = preview.get("source_run_id")
    if not isinstance(source_run_id, str):
        raise ValueError("缺少来源运行")
    confirmed = {key: value for key, value in preview.items() if key not in {"source_run_id", "retry_warning"}}
    return execute_run(batch_dir, confirmed, gateway, stop_event=stop_event, on_event=on_event,
                       source_run_id=source_run_id)
