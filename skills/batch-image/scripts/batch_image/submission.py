"""桌面预检、独立试跑和可恢复的正式提交。"""

from __future__ import annotations

import os
from pathlib import Path

from . import runner
from .capabilities import PARAMETER_FIELDS, check_parameters, load_probe, save_probe
from .manifest import MAX_CONCURRENCY, canonical, read_json, sha, valid_int
from .provider import validate_endpoint
from .workbench import (_checked, _run_path, _selected, _verify, batch_operation,
                        create_run_snapshot, load_candidate_snapshot, load_run_snapshot, record_artifact)


_BACKGROUNDS = {"default", "opaque", "transparent"}
_RUN_PARAMETER_FIELDS = (*PARAMETER_FIELDS, "background")


def _run_parameters(value):
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value).difference(PARAMETER_FIELDS)
            or any(not (item is None or (valid_int(item, 1, 10) if key == "n"
                                         else isinstance(item, str) and item.strip()))
                   for key, item in value.items())):
        raise ValueError("运行参数无效：请重新设置尺寸、质量、格式和输出数量")
    return dict(value)


def _task(candidate, item, model, background, run_params=None):
    params = dict(item["params"])
    # 新运行显式传入 run_params（包括空字典）时，从网关默认开始。
    # 只有历史/续跑调用传入 None，才保留候选快照中的旧参数。
    if run_params is not None:
        for key in _RUN_PARAMETER_FIELDS:
            params.pop(key, None)
    for key, value in (run_params or {}).items():
        if value is None:
            params.pop(key, None)
        else:
            params[key] = value
    params.update(model=model, prompt=item["prompt"])
    if background in {"opaque", "transparent"}:
        params["background"] = background
    return {"id": item["id"], "operation": "edit", "params": params,
            "files": [{"field": "image[]", "path": str(Path(candidate["source_dir"]) / item["path"]),
                       "sha256": item["sha256"]}]}


def _choices(model, background, user_limit):
    if not isinstance(model, str) or not model.strip() or background not in _BACKGROUNDS:
        raise ValueError("请选择当前网关的生图模型和背景")
    if not valid_int(user_limit, 1, MAX_CONCURRENCY):
        raise ValueError(f"并发上限必须为 1–{MAX_CONCURRENCY}")


def _capability_rows(catalog, tasks):
    return [{"id": task["id"], **row} for task in tasks for row in
            check_parameters(catalog, task["params"]["model"], task["operation"], task["params"])]


def _probe_confirmed(record):
    return (isinstance(record, dict) and valid_int(record.get("http_status"), 200, 299)
            and record.get("outcome") in {"transparent", "mixed", "opaque"})


def preview_run(batch_dir, ids, endpoint, catalog, model, background, user_limit, *, run_params=None,
                require_pilot=False, route_alias=None, route_config_identity=None):
    endpoint = validate_endpoint(endpoint)
    _choices(model, background, user_limit)
    batch_dir = _checked(Path(batch_dir))
    candidate = load_candidate_snapshot(batch_dir)
    run_params = _run_parameters(run_params)
    tasks = [_task(candidate, item, model, background, run_params) for item in _selected(candidate, ids)]
    counts = [task["params"].get("n", 1) for task in tasks]
    if not all(valid_int(count, 1, 10) for count in counts):
        raise ValueError("每个任务的输出数量 n 必须为 1–10")
    rows = _capability_rows(catalog, tasks)
    limit = min(user_limit, catalog.max_concurrency or MAX_CONCURRENCY)
    effective = {}
    for task in tasks:
        values = {"n": 1, **{key: value for key, value in task["params"].items() if key in PARAMETER_FIELDS}}
        effective.setdefault(canonical(values), values)
    explicit = {key for key, value in (run_params or {}).items() if value not in (None, "default")}
    if background != "default":
        explicit.add("background")
    route_alias = route_alias if route_alias is not None else getattr(catalog, "route_alias", None)
    route_config_identity = (route_config_identity if route_config_identity is not None
                             else getattr(catalog, "route_config_identity", None))
    probe_by_id = {task["id"]: load_probe(batch_dir, endpoint, task,
                                           route_alias=route_alias,
                                           route_config_identity=route_config_identity)
                   for task in tasks}
    probe_required_ids = []
    if require_pilot and explicit:
        uncertain_ids = {row["id"] for row in rows
                         if row["state"] == "unknown" and row.get("field") in explicit}
        probe_required_ids = [task["id"] for task in tasks
                              if task["id"] in uncertain_ids
                              and not _probe_confirmed(probe_by_id.get(task["id"]))]
    return {"batch_dir": str(batch_dir), "candidate_sha256": sha(canonical(candidate)),
            "selected_ids": list(ids), "endpoint": endpoint, "model": model, "background": background,
            "run_params": run_params, "effective_parameters": list(effective.values()),
            "user_limit": user_limit, "gateway_limit": catalog.max_concurrency, "max_concurrency": limit,
            "initial_concurrency": min(2, limit), "task_count": len(tasks), "expected_images": sum(counts),
            "checks": rows, "conflicts": [row for row in rows if row["state"] == "conflict"],
            "unknown": [row for row in rows if row["state"] == "unknown"],
            "probed_ids": [task["id"] for task in tasks if _probe_confirmed(probe_by_id.get(task["id"]))],
            "probe_required_ids": probe_required_ids,
            "pilot_passed": not probe_required_ids,
            "route_alias": route_alias,
            "route_config_identity": route_config_identity}


def probe_task(batch_dir, task_id, gateway, catalog, model, background, *, run_params=None):
    batch_dir = _checked(Path(batch_dir))
    _choices(model, background, 1)
    with batch_operation(batch_dir):
        if catalog.source == "codex_plus_plus":
            catalog = gateway.discover()
        candidate = load_candidate_snapshot(batch_dir)
        row, = _verify(candidate, [task_id])
        task = _task(candidate, row, model, background, _run_parameters(run_params))
        if any(check["state"] == "conflict" for check in _capability_rows(catalog, [task])):
            raise ValueError("试跑参数与网关能力冲突")
        if not valid_int(task["params"].get("n", 1), 1, 10):
            raise ValueError("试跑输出数量 n 必须为 1–10")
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


def execute_run(batch_dir, preview, gateway, *, stop_event=None, on_event=None, source_run_id=None):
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
                     "endpoint": preview["endpoint"]}
        if source_run_id is not None:
            from .uncertain_review import validate_retry_launch

            validate_retry_launch(batch_dir, source_run_id, preview)
            scheduler["source_run_id"] = source_run_id
        catalog = gateway.discover()
        refreshed = preview_run(batch_dir, preview["selected_ids"], gateway.endpoint, catalog,
                                preview["model"], preview["background"], preview["user_limit"],
                                run_params=preview.get("run_params"))
        if refreshed != preview:
            raise ValueError("网关能力或提交设置已变更，请重新预检")
        if stop_event is not None and stop_event.is_set():
            return {"counts": {}, "scheduler": {"state": "paused"}, "run_id": None}
        run = create_run_snapshot(batch_dir, preview["selected_ids"], preview["model"], preview["background"],
                                  scheduler, run_params=refreshed["run_params"])
        batch = WorkbenchRun(batch_dir, run["run_id"])
        plan = {"batch_dir": str(batch.folder), "endpoint": gateway.endpoint, "concurrency": preview["user_limit"],
                "requests": [_task(candidate, item, run["model"], run["background"], run.get("run_params"))
                             for item in _selected(candidate, run["selected_ids"])]}
        batch.init(plan)
        return _schedule(batch, plan, gateway, catalog.max_concurrency, stop_event, on_event)


def _schedule(batch, plan, gateway, gateway_cap, stop_event, on_event, *, resume_concurrency=None):
    def emit(event):
        if on_event is not None:
            on_event({"run_id": batch.run_id, **event})

    status = runner.schedule(batch, plan, gateway.api_key, adaptive=True, stop_event=stop_event,
                             on_event=emit, gateway_cap=gateway_cap, resume_concurrency=resume_concurrency)
    return {**status, "run_id": batch.run_id}


def resume_run(batch_dir, run_id, gateway, *, stop_event=None, on_event=None, resume_concurrency=None):
    batch_dir = _checked(Path(batch_dir))
    with batch_operation(batch_dir):
        batch = WorkbenchRun(batch_dir, run_id)
        plan = batch.load()
        if gateway.endpoint != plan["endpoint"]:
            raise ValueError("继续时须使用原运行网关")
        pending = [task for task in plan["requests"] if batch.get(task)["state"] in ("pending", "blocked")]
        run = load_run_snapshot(batch_dir, run_id)
        # 网关降限时收紧；未声明或升限时沿用已确认的上限。
        cap = run["scheduler"]["gateway_limit"]
        if pending and not (stop_event and stop_event.is_set()):
            catalog = gateway.discover()
            if any(row["state"] == "conflict" for row in _capability_rows(catalog, pending)):
                raise ValueError("原运行模型已下线或原参数与当前网关能力冲突")
            cap = min(cap or MAX_CONCURRENCY, catalog.max_concurrency or MAX_CONCURRENCY)
        return _schedule(batch, plan, gateway, cap, stop_event, on_event, resume_concurrency=resume_concurrency)


def run_status(batch_dir, run_id):
    batch_dir = _checked(Path(batch_dir))
    batch = WorkbenchRun(batch_dir, run_id)
    plan = batch.load()
    run = load_run_snapshot(batch_dir, run_id)
    return {**runner.adaptive_status(batch, plan, gateway_cap=run["scheduler"]["gateway_limit"]), "run_id": run_id}
