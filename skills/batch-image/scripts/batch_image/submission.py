"""桌面预检、独立试跑和可恢复的正式提交。"""

from __future__ import annotations

import os
from pathlib import Path
from threading import Lock

from . import runner
from .capabilities import PARAMETER_FIELDS, check_parameters, load_probe, save_probe
from .manifest import MAX_CONCURRENCY, canonical, read_json, sha, valid_int
from .parameter_adapter import adapt_parameters
from .provider import validate_endpoint
from .workbench import (GROUP_LABELS, _checked, _run_path, _selected, _verify, batch_operation,
                        create_run_snapshot, list_workbench_runs, load_candidate_snapshot, load_run_snapshot,
                        previously_submitted_ids,
                        record_artifact, record_first_batch_send)


_BACKGROUNDS = {"default", "opaque", "transparent"}
_RUN_PARAMETER_FIELDS = (*PARAMETER_FIELDS, "background", "area", "aspect_ratio", "image_size", "num_images")
_SELECTION_FIELDS = {"size", "resolution", "ratio", "quality", "n", "background", "output_format"}


def _run_parameters(value):
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value).difference(PARAMETER_FIELDS)
            or any(not (item is None or (valid_int(item, 1, 10) if key == "n"
                                         else isinstance(item, str) and item.strip()))
                   for key, item in value.items())):
        raise ValueError("运行参数无效：请重新设置尺寸、质量、格式和输出数量")
    return dict(value)


def _selection(value, inherit_fields):
    if value is not None and (not isinstance(value, dict) or set(value).difference(_SELECTION_FIELDS)
                              or any(item is not None and type(item) not in (str, int) for item in value.values())):
        raise ValueError("运行参数无效：请重新设置分组参数")
    if (not isinstance(inherit_fields, (list, tuple))
            or any(not isinstance(name, str) or name not in PARAMETER_FIELDS for name in inherit_fields)):
        raise ValueError("沿用的冻结参数无效")
    return None if value is None else dict(value), sorted(set(inherit_fields))


def _task(candidate, item, model, background, run_params=None, *, inherit_fields=(), wire_params=None):
    params = dict(item["params"])
    if run_params is not None:
        for key in _RUN_PARAMETER_FIELDS:
            if key not in inherit_fields:
                params.pop(key, None)
    for key, value in (run_params or {}).items():
        if value is None:
            params.pop(key, None)
        else:
            params[key] = value
    if background in {"opaque", "transparent"}:
        params["background"] = background
    kind = item.get("group_kind", "edit")
    if kind != "edit" and run_params is None:
        params.setdefault("n", 1)
    if wire_params is not None:
        params = dict(wire_params)
    params.update(model=model, prompt=item["prompt"])
    if kind == "text":
        return {"id": item["id"], "operation": "generate", "params": params, "files": []}
    files = [{"field": "image[]", "path": str(Path(candidate["source_dir"]) / item["path"]),
              "sha256": item["sha256"]}]
    if kind == "shared" and "reference_path" in item:
        files.append({"field": "image[]", "path": item["reference_path"], "sha256": item["reference_sha256"]})
    return {"id": item["id"], "operation": "edit", "params": params, "files": files}


def _wire_values(task):
    return {key: val for key, val in task["params"].items() if key not in ("model", "prompt")}


def _request_configuration(candidate, item, catalog, model, background, run_params, selection, inherit_fields,
                           endpoint, route_alias, *, frozen_wire=None):
    """计算一次发送参数；预检、单项试跑和批量提交均使用此入口。"""
    if frozen_wire is not None:
        return _task(candidate, item, model, background, wire_params=frozen_wire), [], set(frozen_wire)
    overrides = {} if selection is not None and run_params is None else run_params
    task = _task(candidate, item, model, background, overrides, inherit_fields=inherit_fields)
    explicit = {k for k, v in (run_params or {}).items() if v not in (None, "default")}
    if background != "default":
        explicit.add("background")
    if selection is None:
        return task, [], explicit
    # 在新运行中，同一字段的分组选择优先于旧控件及冻结参数。背景由提交页决定。
    before = _wire_values(task)
    chosen = {key: before[key] for key in (*PARAMETER_FIELDS, "background") if key in before}
    if {"resolution", "ratio"} & selection.keys():
        chosen.pop("size", None)
    chosen.update(selection)
    chosen["background"] = background
    gateway = {**catalog.models.get(model, {}), "endpoint": endpoint}
    if route_alias is not None:
        gateway["route_alias"] = route_alias
    inherited_count = "n" in inherit_fields and "n" not in selection and "n" not in (run_params or {})
    adapted = adapt_parameters(model, chosen, gateway, operation=task["operation"], inherit_single=inherited_count)
    task["params"] = {**{key: val for key, val in before.items() if key not in _RUN_PARAMETER_FIELDS},
                      **adapted["params"], "model": model, "prompt": item["prompt"]}
    rows = [row for row in adapted["checks"] if row["state"] != "omitted"]
    explicit.update(row["wire_field"] for row in rows if row["field"] != "response_format")
    return task, rows, explicit


def _choices(model, background, user_limit):
    if not isinstance(model, str) or not model.strip() or background not in _BACKGROUNDS:
        raise ValueError("请选择当前网关的生图模型和背景")
    if not valid_int(user_limit, 1, MAX_CONCURRENCY):
        raise ValueError(f"并发上限必须为 1–{MAX_CONCURRENCY}")


def _capability_rows(catalog, tasks):
    return [{"id": task["id"], **row} for task in tasks for row in
            check_parameters(catalog, task["params"]["model"], task["operation"], task["params"])]


def _probe_confirmed(record, wire):
    if not isinstance(record, dict) or not valid_int(record.get("http_status"), 200, 299):
        return False
    requested = wire.get("background")
    if requested in {"transparent", "opaque"}:
        return record.get("outcome") == requested
    return record.get("outcome") in {"transparent", "mixed", "opaque"}


def _assemble(candidate, ids, catalog, model, background, run_params, selection, inherit_fields,
              endpoint, route_alias, frozen_wire_by_id=None):
    tasks, checks, explicit_by_id = [], [], {}
    for item in _selected(candidate, ids):
        task, adapter_rows, explicit = _request_configuration(
            candidate, item, catalog, model, background, run_params, selection, inherit_fields,
            endpoint, route_alias, frozen_wire=None if frozen_wire_by_id is None else frozen_wire_by_id[item["id"]])
        info = {"group_id": item.get("group_id", "edit"), "group_kind": item.get("group_kind", "edit")}
        checks.extend({"id": item["id"], **info, **row} for row in adapter_rows)
        # 独立保留网关操作、组合与透明格式检查；已转换的字段由适配器报告。
        mapped_wires = {row["wire_field"] for row in adapter_rows}
        checks.extend({**row, **info} for row in _capability_rows(catalog, [task])
                      if row["field"] not in mapped_wires or row.get("reason") == "model_missing")
        explicit_by_id[item["id"]] = explicit
        tasks.append(task)
    return tasks, checks, explicit_by_id


def preview_run(batch_dir, ids, endpoint, catalog, model, background, user_limit, *, run_params=None,
                require_pilot=False, route_alias=None, route_config_identity=None, parameter_selection=None,
                inherit_fields=(), frozen_wire_by_id=None):
    endpoint = validate_endpoint(endpoint)
    _choices(model, background, user_limit)
    batch_dir = _checked(Path(batch_dir))
    candidate = load_candidate_snapshot(batch_dir)
    run_params = _run_parameters(run_params)
    parameter_selection, inherit_fields = _selection(parameter_selection, inherit_fields)
    route_alias = route_alias if route_alias is not None else getattr(catalog, "route_alias", None)
    route_config_identity = (route_config_identity if route_config_identity is not None
                             else getattr(catalog, "route_config_identity", None))
    tasks, rows, explicit_by_id = _assemble(candidate, ids, catalog, model, background, run_params,
                                             parameter_selection, inherit_fields, endpoint, route_alias,
                                             frozen_wire_by_id)
    counts = [runner.expected_image_count(task["params"]) for task in tasks]
    if not all(valid_int(count, 1, 10) for count in counts):
        raise ValueError("每个任务的输出数量必须为 1–10")
    limit = min(user_limit, catalog.max_concurrency or MAX_CONCURRENCY)
    wire_by_id = {task["id"]: _wire_values(task) for task in tasks}
    grouped_wire = {canonical(values): values for values in wire_by_id.values()}
    groups = {}
    for item, count in zip(_selected(candidate, ids), counts):
        kind = item.get("group_kind", "edit")
        group_id = item.get("group_id", "edit")
        group = groups.setdefault(group_id, {"id": group_id, "kind": kind,
                                  "name": item.get("group_name", GROUP_LABELS[kind]),
                                  "request_count": 0, "expected_images": 0})
        if kind == "shared" and "reference_path" in item:
            group["reference_path"] = item["reference_path"]
        group["request_count"] += 1
        group["expected_images"] += count
    effective = {}
    for task, count in zip(tasks, counts):
        values = {"n": count, **{key: value for key, value in task["params"].items() if key in PARAMETER_FIELDS}}
        effective.setdefault(canonical(values), values)
    records = {task["id"]: load_probe(batch_dir, endpoint, task,
                                      route_alias=route_alias, route_config_identity=route_config_identity)
               for task in tasks}
    probed = {task_id: record for task_id, record in records.items() if _probe_confirmed(record, wire_by_id[task_id])}
    accepted_settings = {canonical(wire_by_id[task_id]) for task_id in probed}
    uncertain_ids = {row["id"] for row in rows if row["state"] == "unknown"
                     and row.get("wire_field", row["field"]) in explicit_by_id[row["id"]]}
    # 每组实际发送参数只需试跑一个代表任务，不为相同设置重复出图。
    needs_pilot = []
    if require_pilot:
        seen = set(accepted_settings)
        for task_id, settings in wire_by_id.items():
            signature = canonical(settings)
            if task_id in uncertain_ids and signature not in seen:
                needs_pilot.append(task_id)
                seen.add(signature)
    return {"batch_dir": str(batch_dir), "candidate_sha256": sha(canonical(candidate)),
            "selected_ids": list(ids), "endpoint": endpoint, "model": model, "background": background,
            "run_params": run_params, "effective_parameters": list(effective.values()),
            "parameter_selection": parameter_selection, "inherit_fields": inherit_fields,
            "wire_parameters": list(grouped_wire.values()), "wire_by_id": wire_by_id,
            "user_limit": user_limit, "gateway_limit": catalog.max_concurrency, "max_concurrency": limit,
            "initial_concurrency": min(2, limit), "task_count": len(tasks), "expected_images": sum(counts),
            "groups": list(groups.values()),
            "checks": rows, "conflicts": [row for row in rows if row["state"] == "conflict"],
            "unknown": [row for row in rows if row["state"] == "unknown"],
            "probed_ids": list(probed), "probe_required_ids": needs_pilot, "require_pilot": require_pilot,
            "actual_models": {task_id: record["actual_model"] for task_id, record in records.items()
                              if record and record.get("actual_model")},
            "pilot_passed": not needs_pilot, "route_alias": route_alias,
            "route_config_identity": route_config_identity}


def probe_task(batch_dir, task_id, gateway, catalog, model, background, *, run_params=None, parameter_selection=None,
               inherit_fields=()):
    batch_dir = _checked(Path(batch_dir))
    _choices(model, background, 1)
    run_params = _run_parameters(run_params)
    selection, inherit_fields = _selection(parameter_selection, inherit_fields)
    with batch_operation(batch_dir):
        if selection is not None or catalog.source == "codex_plus_plus":
            fresh = gateway.discover()
            if selection is not None and fresh != catalog:
                raise ValueError("网关能力或路由已变更，请刷新模型后再试跑")
            catalog = fresh
        candidate = load_candidate_snapshot(batch_dir)
        _verify(candidate, [task_id])
        (task,), rows, _ = _assemble(candidate, [task_id], catalog, model, background, run_params,
                                      selection, inherit_fields, gateway.endpoint, catalog.route_alias)
        if any(check["state"] == "conflict" for check in rows):
            raise ValueError("试跑参数与网关能力冲突")
        if not valid_int(runner.expected_image_count(task["params"]), 1, 10):
            raise ValueError("试跑输出数量必须为 1–10")
        record = gateway.probe(task)
        save_probe(batch_dir, record)
        return record


class WorkbenchRun(runner.Batch):
    def __init__(self, batch_dir, run_id):
        super().__init__(_checked(_run_path(batch_dir, run_id)))
        self.batch_dir = batch_dir
        self.run_id = run_id
        self.images = _checked(self.folder / "raw", missing_ok=True)
        self.states = _checked(self.states, missing_ok=True)
        self.snapshot = _checked(self.snapshot, missing_ok=True)

    def init(self, plan):
        self.states.mkdir()
        for task in plan["requests"]:
            self.set(task, "pending")
        runner.write_json(self.snapshot, {"plan": plan, "confirmation": sha(canonical(plan))})

    def load(self):
        record = read_json(_checked(self.snapshot))
        plan = record["plan"]
        if (record["confirmation"] != sha(canonical(plan)) or plan["batch_dir"] != str(self.folder)
                or not self.states.is_dir()):
            raise ValueError("运行快照或目录不匹配")
        return plan

    def output_folder(self, task):
        owned = []
        _checked(self.images, missing_ok=True)
        try:
            self.images.mkdir()
        except FileExistsError:
            if not _checked(self.images).is_dir():
                raise
        else:
            owned.append(self.images)
        dest = _checked(self.images / task["id"], missing_ok=True)
        dest.mkdir()
        owned.append(dest)
        return dest, owned

    def save_output(self, task, path, data, *, owned_dirs=()):
        path = _checked(path, missing_ok=True)
        with path.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        record_artifact(self.batch_dir, "raw", path, {"run_id": self.run_id, "task_id": task["id"]},
                        owned_dirs=owned_dirs)


class RunRetryInbox:
    """界面只发送命令，持有批次锁的调度线程负责修改队列。"""

    def __init__(self, *, enabled=False, max_retries=3):
        self._lock = Lock()
        self._run_id = None
        self._commands = []
        self.set_policy(enabled, max_retries)

    def set_policy(self, enabled, max_retries):
        _check_retry_limit(max_retries)
        with self._lock:
            self._policy = (bool(enabled), max_retries)

    def enqueue(self, run_id, selected_ids):
        if (not isinstance(selected_ids, (list, tuple)) or not selected_ids
                or any(not isinstance(task_id, str) for task_id in selected_ids)):
            raise ValueError("请选择此运行中待重试的任务")
        with self._lock:
            if self._run_id is None or self._run_id != run_id:
                return False
            self._commands.append(tuple(selected_ids))
            return True

    def _open(self, run_id):
        with self._lock:
            self._run_id = run_id
            self._commands.clear()

    def _read(self, *, close=False, close_if_idle=None):
        with self._lock:
            commands, self._commands = self._commands, []
            closed = close or (not commands and self._policy == close_if_idle)
            if closed:
                self._run_id = None
            return (*self._policy, commands, closed)


def _check_retry_limit(max_retries):
    if not valid_int(max_retries, 1, 99):
        raise ValueError("重试次数上限必须为 1–99")


def queue_run_retry(batch_dir, run_id, selected_ids, *, max_retries=3):
    """持久化最新运行中勾选的安全重试项，不发送请求。"""
    from .uncertain_review import _registry_by_task, safe_rate_limit_retryable

    _check_retry_limit(max_retries)
    batch_dir = _checked(Path(batch_dir))
    with batch_operation(batch_dir):
        runs = list_workbench_runs(batch_dir)
        if not runs or runs[0]["run_id"] != run_id:
            raise ValueError("只能将此批次的最新运行加入重试队列")
        batch = WorkbenchRun(batch_dir, run_id)
        plan = batch.load()
        tasks = {task["id"]: task for task in plan["requests"]}
        if (not isinstance(selected_ids, (list, tuple)) or not selected_ids
                or any(not isinstance(task_id, str) or task_id not in tasks for task_id in selected_ids)
                or len(set(selected_ids)) != len(selected_ids)):
            raise ValueError("请选择此运行中待重试的任务")
        rows = {task_id: batch.get(task) for task_id, task in tasks.items()}
        registered = _registry_by_task(batch_dir, run_id)
        for task_id in selected_ids:
            row = rows[task_id]
            if (row.get("retry_count", 0) >= max_retries
                    or not safe_rate_limit_retryable(batch, tasks[task_id], row, registered=registered)):
                raise ValueError(f"{task_id} 不符合安全重试条件或已达重试次数上限")
        order = max((row.get("retry_order", 0) for row in rows.values()), default=0)
        for offset, task_id in enumerate(selected_ids, 1):
            batch.set(tasks[task_id], "retry_pending", **runner.retry_queue_details(rows[task_id], order + offset))
        return run_status(batch_dir, run_id)


def execute_run(batch_dir, preview, gateway, *, stop_event=None, on_event=None, source_run_id=None, auto_retry=False,
                retry_inbox=None):
    batch_dir = _checked(Path(batch_dir))
    if preview["endpoint"] != gateway.endpoint or preview["batch_dir"] != str(batch_dir):
        raise ValueError("批次或网关与已确认的设置不同")
    if preview["conflicts"]:
        raise ValueError("存在网关参数冲突，不能提交")
    if preview.get("probe_required_ids"):
        raise ValueError("当前设置尚未完成单图试跑，请先试跑后再提交")
    with batch_operation(batch_dir):
        candidate = load_candidate_snapshot(batch_dir)
        if sha(canonical(candidate)) != preview["candidate_sha256"]:
            raise ValueError("候选快照已变更，请重新预检")
        if stop_event is not None and stop_event.is_set():
            return {"counts": {}, "scheduler": {"state": "paused"}, "run_id": None}
        scheduler = {"user_limit": preview["user_limit"], "gateway_limit": preview["gateway_limit"],
                     "endpoint": preview["endpoint"],
                     "formal": True,
                     "route_alias": preview.get("route_alias"), "route_config_identity": preview.get("route_config_identity")}
        frozen_wire = None
        if source_run_id is not None:
            from .uncertain_review import validate_retry_launch

            if auto_retry:
                frozen_wire = validate_retry_launch(batch_dir, source_run_id, preview, auto_retry=True)
            else:
                frozen_wire = validate_retry_launch(batch_dir, source_run_id, preview)
            scheduler["source_run_id"] = source_run_id
        elif previously_submitted_ids(batch_dir).intersection(preview["selected_ids"]):
            raise ValueError("所选任务已经提交，请继续原运行或在待核查列表重跑")
        catalog = gateway.discover()
        refreshed = preview_run(batch_dir, preview["selected_ids"], gateway.endpoint, catalog,
                                preview["model"], preview["background"], preview["user_limit"],
                                run_params=preview.get("run_params"), require_pilot=preview.get("require_pilot", False),
                                parameter_selection=preview.get("parameter_selection"),
                                inherit_fields=preview.get("inherit_fields", ()), frozen_wire_by_id=frozen_wire)
        if refreshed != preview:
            raise ValueError("网关能力或提交设置已变更，请重新预检")
        if stop_event is not None and stop_event.is_set():
            return {"counts": {}, "scheduler": {"state": "paused"}, "run_id": None}
        run = create_run_snapshot(batch_dir, preview["selected_ids"], preview["model"], preview["background"],
                                  scheduler, run_params=refreshed["run_params"], wire_by_id=refreshed["wire_by_id"],
                                  retry_of=source_run_id)
        batch = WorkbenchRun(batch_dir, run["run_id"])
        plan = {"batch_dir": str(batch.folder), "endpoint": gateway.endpoint, "concurrency": preview["user_limit"],
                "requests": [_task(candidate, item, run["model"], run["background"],
                                   wire_params=refreshed["wire_by_id"][item["id"]])
                             for item in _selected(candidate, run["selected_ids"])]}
        batch.init(plan)
        try:
            return _schedule(batch, plan, gateway, catalog.max_concurrency, stop_event, on_event,
                             retry_inbox=retry_inbox)
        finally:
            if source_run_id is None:
                record_first_batch_send(batch_dir)


def _schedule(batch, plan, gateway, gateway_cap, stop_event, on_event, *, resume_concurrency=None,
              retry_inbox=None):
    def emit(event):
        if on_event is not None:
            on_event({"run_id": batch.run_id, **event})

    if retry_inbox is not None:
        retry_inbox._open(batch.run_id)
    try:
        status = runner.schedule(batch, plan, gateway.api_key, adaptive=True, stop_event=stop_event,
                                 on_event=emit, gateway_cap=gateway_cap, resume_concurrency=resume_concurrency,
                                 retry_inbox=retry_inbox)
    finally:
        if retry_inbox is not None:
            retry_inbox._read(close=True)
    return {**status, "run_id": batch.run_id}


def resume_run(batch_dir, run_id, gateway, *, stop_event=None, on_event=None, resume_concurrency=None,
               retry_inbox=None):
    from .uncertain_review import is_explicit_rate_limit, retry_taken_by_children

    batch_dir = _checked(Path(batch_dir))
    with batch_operation(batch_dir):
        batch = WorkbenchRun(batch_dir, run_id)
        plan = batch.load()
        if gateway.endpoint != plan["endpoint"]:
            raise ValueError("继续时须使用原运行网关")
        taken = retry_taken_by_children(batch_dir, run_id) if retry_inbox is not None else set()
        pending = []
        for task in plan["requests"]:
            row = batch.get(task)
            if (row["state"] in ("pending", "blocked", "retry_pending")
                    or (retry_inbox is not None and task["id"] not in taken and is_explicit_rate_limit(row))):
                pending.append(task)
        run = load_run_snapshot(batch_dir, run_id)
        # 网关降限时收紧；未声明或升限时沿用已确认的上限。
        cap = run["scheduler"]["gateway_limit"]
        if pending and not (stop_event and stop_event.is_set()):
            conflicting = previously_submitted_ids(batch_dir, resume_run_id=run_id).intersection(
                task["id"] for task in pending)
            if conflicting:
                raise ValueError("其他运行已经派发这些任务，不能继续此运行：" + "、".join(sorted(conflicting)))
            catalog = gateway.discover()
            for name in ("route_alias", "route_config_identity"):
                original = run["scheduler"].get(name)
                if original is not None and original != getattr(catalog, name, None):
                    raise ValueError("网关路由已变更，请恢复原路由后继续此运行")
            if any(row["state"] == "conflict" for row in _capability_rows(catalog, pending)):
                raise ValueError("原运行模型已下线或原参数与当前网关能力冲突")
            cap = min(cap or MAX_CONCURRENCY, catalog.max_concurrency or MAX_CONCURRENCY)
        try:
            return _schedule(batch, plan, gateway, cap, stop_event, on_event,
                             resume_concurrency=resume_concurrency, retry_inbox=retry_inbox)
        finally:
            if not (run.get("retry_of") or run["scheduler"].get("source_run_id")):
                record_first_batch_send(batch_dir)


def run_status(batch_dir, run_id):
    from .uncertain_review import (REVIEWABLE_STATES, _registry_by_task, is_explicit_rate_limit, retry_taken_by_children,
                                   safe_rate_limit_retryable)

    batch_dir = _checked(Path(batch_dir))
    batch = WorkbenchRun(batch_dir, run_id)
    plan = batch.load()
    run = load_run_snapshot(batch_dir, run_id)
    status = runner.adaptive_status(batch, plan, gateway_cap=run["scheduler"]["gateway_limit"])
    reviewable = [row for row in status["requests"] if row["state"] in REVIEWABLE_STATES]
    if reviewable:
        try:
            taken = retry_taken_by_children(batch_dir, run_id)
        except (OSError, ValueError):
            taken = None
        candidates = []
        for row in reviewable:
            superseded = taken is not None and row["id"] in taken
            if superseded:
                row["superseded"] = True
            if is_explicit_rate_limit(row):
                row["retry_eligible"] = False
                if taken is not None and not superseded:
                    candidates.append(row)
        if candidates:
            try:
                registered = _registry_by_task(batch_dir, run_id)
            except (OSError, ValueError):
                return {**status, "run_id": run_id}
            tasks = {task["id"]: task for task in plan["requests"]}
            for row in candidates:
                row["retry_eligible"] = safe_rate_limit_retryable(batch, tasks[row["id"]], row, registered=registered)
    return {**status, "run_id": run_id}
