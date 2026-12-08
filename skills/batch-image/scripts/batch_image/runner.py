"""请求状态、批次锁和限并发调度。"""

from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from datetime import timezone
from email.utils import parsedate_to_datetime
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import statistics
import tempfile
from threading import Event, Lock
import time
from urllib.parse import urlsplit

from . import provider
from .manifest import MAX_CONCURRENCY, canonical, read_json, read_source, sha, valid_int
from .timing import TimingLog

VALID_STATES = {"pending", "retry_pending", "sending", "done", "failed", "uncertain", "blocked"}
SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
EXPLICIT_RATE_LIMIT_CODES = {
    "rate_limit_exceeded", "rate_limited", "too_many_requests", "request_rate_limit_exceeded",
    "concurrency_limit_exceeded", "concurrent_requests_limit_exceeded", "requests_per_minute_exceeded",
}
BACKGROUND_REJECTION_CODE = "tokenhub_image_background_unsupported"
PARAMETER_REJECTED = "parameter_rejected"
RATE_LIMIT_WINDOW = 60
_gateway_guard = Lock()
_active_gateways = set()
_gateway_cooldowns = {}


def _gateway_key(endpoint):
    parts = urlsplit(provider.validate_endpoint(endpoint))
    return (parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80), parts.path)


def gateway_cooldown_deadline(endpoint):
    """同一工作台进程内，共用网关的运行沿用冷却截止时间。"""
    key = _gateway_key(endpoint)
    with _gateway_guard:
        now = time.time()
        for expired in [key for key, deadline in _gateway_cooldowns.items() if deadline <= now]:
            del _gateway_cooldowns[expired]
        return _gateway_cooldowns.get(key, 0)


def write_json(path, value):
    fd, tmp = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(canonical(value) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextmanager
def batch_lock(batch, *, lock_path=None):
    # 锁由操作系统随进程退出释放。不要删除锁文件。
    with (lock_path if lock_path is not None else batch / ".lock").open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("此批次已由另一个进程执行") from exc
        yield


class Batch:
    def __init__(self, folder):
        self.folder = folder
        self.states = folder / "requests"
        self.images = folder / "images"
        self.cooldown = folder / "cooldown.json"
        self.performance = folder / "performance.json"
        self.snapshot = folder / "snapshot.json"
        self.adaptive_policy = folder / "scheduler.json"

    def init(self, plan):
        self.folder.mkdir(parents=True, exist_ok=False)
        self.states.mkdir()
        self.images.mkdir()
        for task in plan["requests"]:
            self.set(task, "pending")
        write_json(self.snapshot, {"plan": plan, "confirmation": sha(canonical(plan))})

    def load(self):
        record = read_json(self.snapshot)
        plan = record["plan"]
        if (not hmac.compare_digest(record["confirmation"], sha(canonical(plan)))
                or plan["batch_dir"] != str(self.folder) or not self.states.is_dir() or not self.images.is_dir()):
            raise ValueError("批次快照或目录不匹配")
        return plan

    def get(self, task):
        path = self.states / (task["id"] + ".json")
        if not path.exists():
            return {"id": task["id"], "state": "uncertain", "reason": "state_record_missing"}
        state = read_json(path)
        if state.get("state") not in VALID_STATES or state.get("id") != task["id"]:
            raise ValueError("请求状态记录不匹配")
        return state

    def set(self, task, state, **details):
        write_json(self.states / (task["id"] + ".json"), {
            "id": task["id"], "state": state, "updated_at": round(time.time(), 3), **details,
        })

    def output_folder(self, task):
        self.images.mkdir(exist_ok=True)
        path = self.images / task["id"]
        path.mkdir(exist_ok=False)
        return path, ()

    def save_output(self, task, path, data, *, owned_dirs=()):
        with path.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

    def limits(self, plan):
        configured = plan["concurrency"]
        policy = read_json(self.cooldown) if self.cooldown.is_file() else {}
        cap = policy.get("concurrency", configured)
        deadline = policy.get("not_before", 0)
        if not valid_int(cap, 1, configured) or type(deadline) not in (int, float) or not math.isfinite(deadline):
            raise ValueError("批次限流记录无效")
        return cap, deadline

    def status(self, plan):
        requests = [self.get(task) for task in plan["requests"]]
        cap, deadline = self.limits(plan)
        result = {"batch_dir": str(self.folder), "requests": requests,
                  "counts": dict(Counter(row["state"] for row in requests)), "next_concurrency": cap}
        remaining = deadline - time.time()
        if remaining > 0:
            result["resume_after_seconds"] = math.ceil(remaining)
        if self.performance.is_file():
            result["performance"] = read_json(self.performance)
        return result


def make_request(task):
    inputs = []
    total = 0
    for item in task["files"]:
        path = Path(item["path"])
        data = read_source(path)
        total += len(data)
        if total > 50 * 1024 * 1024:
            raise ValueError("单个请求的输入文件总大小超过 50 MiB")
        if not hmac.compare_digest(sha(data), item["sha256"]):
            raise ValueError("参考文件内容与确认版本不同")
        inputs.append((item["field"], path.name, data))
    return provider.prepare(task, inputs)


def submit(batch, task, endpoint, api_key, *, can_send=None, on_halt=None,
           on_parameter_halt=None, timing=None, attempt=None, before_send=None):
    if timing is not None:
        timing.request(attempt, "preparing")
    try:
        prepared = make_request(task)
    except (OSError, TypeError, ValueError):
        return "blocked", {"reason": "input_unavailable_or_changed"}, None

    if can_send is not None and not can_send():
        return "pending", {}, None
    if before_send is not None:
        before_send()
    if timing is not None:
        timing.request(attempt, "http_started")
    started = time.perf_counter()
    try:
        response = provider.send(endpoint, api_key, prepared, 180)
    except (OSError, ValueError):
        http_end = time.perf_counter()
        if timing is not None:
            timing.request(attempt, "http_ended")
        outcome = "uncertain", {"reason": "no_confirmed_response"}, None
    else:
        http_end = time.perf_counter()
        if timing is not None:
            timing.request(attempt, "http_ended")
        if on_halt is not None and response.status in (401, 403, 429):
            on_halt()
        outcome = process_response(batch, task, response, api_key)
        if on_parameter_halt is not None and outcome[2] and outcome[2][0] == PARAMETER_REJECTED:
            on_parameter_halt(outcome[2][1])
    if timing is not None:
        timing.request(attempt, "outputs_finished")
    outcome[1]["_timing"] = (started, http_end, time.perf_counter())
    return outcome


def _error_fields(body):
    if len(body) > 64 * 1024:
        return {}
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    error = payload.get("error", payload) if isinstance(payload, dict) else None
    return error if isinstance(error, dict) else {}


def _explicit_rate_limit(body):
    error = _error_fields(body)
    return any(
        isinstance(value, str) and value.lower() in EXPLICIT_RATE_LIMIT_CODES
        for value in (error.get("code"), error.get("type"))
    )


def parameter_rejection(response):
    if response.status == 400 and _error_fields(response.body).get("code") == BACKGROUND_REJECTION_CODE:
        return {"reason": PARAMETER_REJECTED, "error_code": BACKGROUND_REJECTION_CODE,
                "error_message": "当前路由不接受透明背景参数",
                "action_options": ["use_gateway_default", "change_model"], "halt_scope": "same_config"}
    return None


def _configuration_signature(task):
    params = {name: value for name, value in task["params"].items() if name != "prompt"}
    return sha(canonical([task["operation"], params]))


class _ParameterHalt:
    def __init__(self, task_rows):
        self._lock = Lock()
        self._rejected = {_configuration_signature(task) for task, row in task_rows
                          if row["state"] == "failed" and row.get("reason") == PARAMETER_REJECTED
                          and row.get("error_code") == BACKGROUND_REJECTION_CODE}
        self.held = False

    def reject(self, signature):
        with self._lock:
            self._rejected.add(signature)

    def allows(self, signature):
        with self._lock:
            return signature not in self._rejected

    def next_task(self, pending):
        while pending:
            task = pending.popleft()
            signature = _configuration_signature(task)
            if self.allows(signature):
                return task, signature
            self.held = True
        return None, None


def expected_image_count(params):
    return params.get("n", params.get("num_images", 1))


def process_response(batch, task, response, api_key):
    result = {"http_status": response.status}
    request_id = response.request_id
    if request_id and SAFE_REQUEST_ID.fullmatch(request_id) and api_key not in request_id:
        result["provider_request_id"] = request_id
    if response.status == 429:
        if _explicit_rate_limit(response.body):
            result["rate_limit_explicit"] = True
        return "uncertain", {**result, "reason": "rate_limited"}, ("rate_limit", response.retry_after)
    rejection = parameter_rejection(response)
    if rejection is not None:
        signature = _configuration_signature(task)
        return "failed", {**result, **rejection, "rejected_config": signature}, (PARAMETER_REJECTED, signature)
    if not 200 <= response.status < 300:
        halt = ("auth", None) if response.status in (401, 403) else None
        if response.status in (400, 401, 403, 404, 413, 415, 422):
            return "failed", {**result, "reason": "request_rejected"}, halt
        return "uncertain", {**result, "reason": "unexpected_http_status"}, halt

    expected = expected_image_count(task["params"])
    try:
        received, invalid = provider.decode_results(response.body)
    except (TypeError, ValueError):
        return "uncertain", {**result, "reason": "unsupported_image_response"}, None

    saved = []
    try:
        if received:
            dest, owned_dirs = batch.output_folder(task)
            for index, ext, data in received:
                image = dest / f"{index:03d}.{ext}"
                batch.save_output(task, image, data, owned_dirs=owned_dirs)
                saved.append({"path": image.relative_to(batch.folder).as_posix(),
                              "sha256": hashlib.sha256(data).hexdigest()})
    except (OSError, ValueError):
        return "uncertain", {**result, "reason": "output_io_error", "outputs": saved}, None
    result["outputs"] = saved
    result["expected_images"] = expected
    result["saved_images"] = len(saved)
    if invalid or len(saved) != expected:
        if invalid:
            result["invalid_output_indices"] = invalid
        return "uncertain", {**result, "reason": "output_count_or_format_mismatch"}, None
    return "done", result, None


def retry_wait(value, fallback=15):
    if type(value) is int and 0 <= value < 10 ** 12:
        return value
    if isinstance(value, str) and value:
        if value.isascii() and value.isdecimal() and len(value) <= 12:
            return int(value)
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return max(0, parsed.timestamp() - time.time())
        except (ValueError, OverflowError, TypeError, OSError):
            pass
    return fallback


class AdaptiveSchedulerPolicy:
    def __init__(self, *, executor_limit, gateway_limit=None, user_limit=None, start=None):
        limits = [bound for bound in (executor_limit, gateway_limit, user_limit) if bound is not None]
        if any(type(bound) is not int or bound < 1 for bound in limits):
            raise ValueError("并发上限必须为正整数")
        self.limit = min(limits)
        self.current = self.limit if start is None else min(start, self.limit)
        self.success_streak = 0
        self.service_streak = 0
        self.rate_limit_recoveries = 0
        self.last_rate_limit_at = 0
        self.state = "ready"
        self.reason = None
        self.not_before = 0

    @property
    def paused(self):
        return self.state in {"cooldown", "paused"}

    def success(self, *, pending=True):
        self.service_streak = 0
        self.success_streak += 1
        if self.success_streak < 8:
            return False
        self.success_streak = 0
        if pending and self.current < self.limit:
            self.current += 1
            return True
        return False

    def uncertain(self):
        self.success_streak = self.service_streak = 0

    def service_error(self):
        self.success_streak = 0
        self.service_streak += 1
        if self.service_streak == 3:
            self.current = max(1, self.current // 2)
            self.state, self.reason = "paused", "service_errors"
            return True
        return False

    def rate_limited(self, retry_after, *, explicit=False, can_escalate=True):
        now = time.time()
        repeated = self.last_rate_limit_at > 0 and 0 <= now - self.last_rate_limit_at <= RATE_LIMIT_WINDOW
        if not repeated:
            self.rate_limit_recoveries = 0
        self.last_rate_limit_at = now
        self.uncertain()
        escalated = can_escalate and (explicit or repeated)
        if escalated:
            if self.rate_limit_recoveries >= 3:
                self.state, self.reason = "paused", "rate_limit_exhausted"
            else:
                self.rate_limit_recoveries += 1
                self.current = max(1, self.current // 2)
                self.state, self.reason = "cooldown", "rate_limit_reduced"
        elif self.reason not in ("rate_limit_reduced", "rate_limit_exhausted"):
            self.state, self.reason = "cooldown", "rate_limit"
        fallback = 15 if self.reason in ("rate_limit_reduced", "rate_limit_exhausted") else 8
        seconds = retry_wait(retry_after, fallback)
        self.not_before = max(self.not_before, now + seconds)
        return {"stop_dispatch": True, "cooldown_seconds": seconds, "escalated": escalated}

    def clear_pause(self):
        if self.state == "cooldown":
            self.state, self.reason, self.not_before = "running", None, 0

    def pause_manual(self):
        self.state, self.reason = "paused", "manual"

    def resume_manual(self):
        if self.state == "paused":
            if self.reason == "rate_limit_exhausted" or self.rate_limit_recoveries >= 3:
                self.rate_limit_recoveries = 0
            if self.not_before:
                self.state, self.reason = "cooldown", "rate_limit"
            else:
                self.state, self.reason = "running", None
            self.service_streak = 0

    def snapshot(self):
        return {"state": self.state, "reason": self.reason, "concurrency": self.current,
                "limit": self.limit, "success_streak": self.success_streak,
                "service_streak": self.service_streak, "not_before": self.not_before,
                "rate_limit_recoveries": self.rate_limit_recoveries, "last_rate_limit_at": self.last_rate_limit_at}


def _load_adaptive_policy(batch, plan, gateway_cap):
    policy = AdaptiveSchedulerPolicy(executor_limit=MAX_CONCURRENCY, gateway_limit=gateway_cap,
                                     user_limit=plan["concurrency"])
    try:
        record = read_json(batch.adaptive_policy)
    except FileNotFoundError:
        return policy
    if not isinstance(record, dict) or not valid_int(record.get("concurrency"), 1, MAX_CONCURRENCY):
        raise ValueError("批次调度记录无效")
    deadline = record.get("not_before")
    last_limit = record.get("last_rate_limit_at", 0)
    if (type(deadline) not in (int, float) or not 0 <= deadline < 10 ** 14
            or type(last_limit) not in (int, float) or not 0 <= last_limit < 10 ** 14
            or record.get("state") not in ("ready", "running", "pausing", "paused", "cooldown", "finished")
            or record.get("reason") not in (None, "manual", "rate_limit", "rate_limit_reduced",
                                            "rate_limit_exhausted", "service_errors", "auth", PARAMETER_REJECTED)
            or not valid_int(record.get("rate_limit_recoveries"), 0, 3)
            or not valid_int(record.get("success_streak"), 0, 7)
            or not valid_int(record.get("service_streak"), 0, 3)):
        raise ValueError("批次调度记录无效")
    policy.current = min(policy.limit, record["concurrency"])
    policy.not_before = deadline
    policy.state, policy.reason = record["state"], record["reason"]
    policy.success_streak, policy.service_streak = record["success_streak"], record["service_streak"]
    policy.last_rate_limit_at = last_limit
    policy.rate_limit_recoveries = record["rate_limit_recoveries"] if last_limit else 0
    return policy


def _adaptive_report(batch, rows, policy):
    rows = list(rows)
    result = {"batch_dir": str(batch.folder), "requests": rows,
              "counts": dict(Counter(row["state"] for row in rows)),
              "next_concurrency": policy.current, "scheduler": policy.snapshot()}
    remaining = policy.not_before - time.time()
    if remaining > 0:
        result["resume_after_seconds"] = math.ceil(remaining)
    if batch.performance.is_file():
        result["performance"] = read_json(batch.performance)
    return result


def adaptive_status(batch, plan, *, gateway_cap=None):
    with ExitStack() as lock:
        try:
            lock.enter_context(batch_lock(batch.folder))
            active = False
        except ValueError:
            active = True
        policy = _load_adaptive_policy(batch, plan, gateway_cap)
        rows = [batch.get(task) for task in plan["requests"]]
        if not active:
            stale = any(row["state"] == "sending" for row in rows)
            rows = [{**row, "state": "uncertain", "reason": "previous_process_interrupted"}
                    if row["state"] == "sending" else row for row in rows]
            if policy.state in ("running", "pausing") or (policy.state == "ready" and stale):
                policy.state, policy.reason = "paused", "interrupted"
        return _adaptive_report(batch, rows, policy)


def performance_summary(samples, *, configured, cap, elapsed):
    events = sorted(event for interval, _, _ in samples if interval[0] < interval[1]
                    for event in ((interval[0], 1), (interval[1], -1)))
    active = peak = 0
    for _, delta in events:
        active += delta
        peak = max(peak, active)
    http_counts = Counter(str(details["http_status"]) for _, _, details in samples if "http_status" in details)
    saved = sum(len(details.get("outputs", ())) for _, _, details in samples)
    durations = sorted(interval[2] - interval[0] for interval, state, _ in samples if state == "done")
    return {
        "configured_concurrency": configured,
        "effective_concurrency": cap,
        "peak_http_requests": peak,
        "wall_seconds": round(elapsed, 3),
        "attempted_requests": len(samples),
        "completed_requests": len(durations),
        "saved_images": saved,
        "images_per_minute": round(saved * 60 / elapsed, 2) if elapsed > 0 else 0,
        "p50_request_seconds": round(statistics.median(durations), 3) if durations else None,
        "p95_request_seconds": round(durations[math.ceil(len(durations) * .95) - 1], 3) if durations else None,
        "http_status_counts": dict(http_counts),
        "rate_limited_requests": http_counts["429"],
    }


def _fixed_schedule(batch, plan, api_key):
    pending, interrupted = deque(), False
    task_rows = [(task, batch.get(task)) for task in plan["requests"]]
    parameter_halt = _ParameterHalt(task_rows)
    for task, row in task_rows:
        state = row["state"]
        if state == "sending":
            batch.set(task, "uncertain", reason="previous_process_interrupted")
            interrupted = True
        elif state in ("pending", "blocked"):
            pending.append(task)
    cap, deadline = batch.limits(plan)
    if not pending or deadline > time.time():
        if interrupted:
            trace = TimingLog(batch.folder, previously=[batch.get(task) for task in plan["requests"]])
            trace.start(concurrency=cap, configured_limit=plan["concurrency"])
            trace.finish("cooldown" if pending else "finished", concurrency=cap,
                         reason="previous_process_interrupted", not_before=deadline)
        return batch.status(plan)

    trace = TimingLog(batch.folder, previously=[batch.get(task) for task in plan["requests"]])
    trace.start(concurrency=cap, configured_limit=plan["concurrency"])
    stopping = False
    final_reason = None
    active = {}
    samples = []
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=cap) as pool:
        while active or (pending and not stopping):
            while pending and not stopping and len(active) < cap:
                if any(f.done() for f in active):
                    break
                task, signature = parameter_halt.next_task(pending)
                if task is None:
                    break
                batch.set(task, "sending")
                attempt = trace.dispatch(task["id"], cap, len(active) + 1)
                active[pool.submit(submit, batch, task, plan["endpoint"], api_key,
                                   can_send=lambda sig=signature: parameter_halt.allows(sig),
                                   on_parameter_halt=parameter_halt.reject,
                                   timing=trace, attempt=attempt)] = (task, attempt)
            if not active:
                break
            completed, _ = wait(active, timeout=0.1, return_when=FIRST_COMPLETED)
            trace.heartbeat(concurrency=cap)
            for future in completed:
                task, attempt = active.pop(future)
                state, details, halt = future.result()
                if halt and halt[0] != PARAMETER_REJECTED:
                    stopping = True
                    final_reason = halt[0]
                    if halt[0] == "rate_limit":
                        deadline = max(deadline, time.time() + retry_wait(halt[1]))
                        # 同一轮收到多条 429 只减半一次，不重发任何接单状态不明的请求。
                        write_json(batch.cooldown, {"not_before": deadline, "concurrency": max(1, cap // 2)})
                        trace.state("rate_limited", concurrency=max(1, cap // 2), reason="rate_limit",
                                    previous_concurrency=cap, not_before=deadline)
                    else:
                        trace.state(halt[0], concurrency=cap, reason=halt[0])
                timing = details.pop("_timing", None)
                if timing is not None:
                    details["elapsed_seconds"] = round(timing[2] - timing[0], 3)
                    samples.append((timing, state, details))
                if state == "pending":
                    parameter_halt.held = True
                batch.set(task, state, **details)
                trace.result(attempt, state, details)
    if samples:
        summary = performance_summary(samples, configured=plan["concurrency"], cap=cap,
                                      elapsed=time.perf_counter() - started)
        write_json(batch.performance, summary)
    if final_reason is None and parameter_halt.held:
        final_reason = PARAMETER_REJECTED
    end_state = ("finished" if not pending and not parameter_halt.held
                 else "cooldown" if final_reason == "rate_limit" else "paused")
    trace.finish(end_state, concurrency=batch.limits(plan)[0], reason=final_reason, not_before=deadline)
    return batch.status(plan)


def retry_queue_details(row, order=None):
    details = {key: value for key, value in row.items() if key not in
               ("id", "state", "updated_at", "retry_order", "retry_eligible")}
    if order is not None:
        details.update(retry_order=order, retry_count=row.get("retry_count", 0))
    return details


def _adaptive_schedule(batch, plan, api_key, *, stop_event=None, on_event=None, gateway_cap=None,
                       resume_concurrency=None, retry_inbox=None):
    stop_event = stop_event or Event()
    endpoint = provider.validate_endpoint(plan["endpoint"])
    key = _gateway_key(endpoint)
    workbench = getattr(batch, "batch_dir", None) is not None
    with _gateway_guard:
        if key in _active_gateways:
            raise ValueError("同一网关已有其他运行正在提交")
        _active_gateways.add(key)
    try:
        policy = _load_adaptive_policy(batch, plan, gateway_cap)
        if workbench:
            from .uncertain_review import is_explicit_rate_limit, retry_taken_by_children, safe_rate_limit_retryable
        elif retry_inbox is not None:
            raise ValueError("只有桌面批次支持回到当前重试队列")
        pending, rows, retry_pending = deque(), {}, []
        tasks = {task["id"]: task for task in plan["requests"]}
        for task_id, task in tasks.items():
            previous = batch.get(task)
            state = previous["state"]
            if state == "sending":
                details = {"retry_count": previous["retry_count"]} if "retry_count" in previous else {}
                batch.set(task, "uncertain", reason="previous_process_interrupted", **details)
                previous = batch.get(task)
            elif state in ("pending", "blocked"):
                pending.append(task)
            elif state == "retry_pending" and workbench:
                retry_pending.append((previous["retry_order"], task_id))
            rows[task_id] = previous
        pending.extend(tasks[task_id] for _, task_id in sorted(retry_pending))
        retry_order = max((order for order, _ in retry_pending), default=0)
        taken = set()
        if workbench and (retry_inbox is not None or retry_pending or any(map(is_explicit_rate_limit, rows.values()))):
            try:
                taken = retry_taken_by_children(batch.batch_dir, batch.run_id)
            except (OSError, ValueError):
                taken = set(tasks)
        retry_candidates = {task_id: None for task_id, row in rows.items()
                            if retry_inbox is not None and task_id not in taken and is_explicit_rate_limit(row)}
        auto, max_retries = False, 3
        counts = Counter(row["state"] for row in rows.values())
        parameter_halt = _ParameterHalt((task, rows[task["id"]]) for task in plan["requests"])
        active, samples = {}, []
        halted = Event()
        escalated_in_round = False
        reported_cooldown = False
        used_cap = policy.current
        trace = None
        last_recorded_concurrency = policy.current

        def can_send():
            return not (stop_event.is_set() or halted.is_set())

        def set_state(task, state, **details):
            task_id = task["id"]
            counts[rows[task_id]["state"]] -= 1
            batch.set(task, state, **details)
            rows[task_id] = batch.get(task)
            counts[state] += 1
            return rows[task_id]

        def retry_safe(task_id, row):
            return (workbench and task_id not in taken
                    and safe_rate_limit_retryable(batch, tasks[task_id], row))

        def public_row(row):
            if workbench and is_explicit_rate_limit(row):
                return {**row, "retry_eligible": retry_safe(row["id"], row)}
            return dict(row)

        def publish(kind, *, row=None, persist=False, message=None):
            nonlocal last_recorded_concurrency
            snapshot = policy.snapshot()
            if persist:
                write_json(batch.adaptive_policy, snapshot)
            if trace is not None and kind not in ("started", "submitted", "completed", "finished"):
                phase = "cooldown" if kind == "cooldown" else ("active" if kind == "resumed" else None)
                trace.state(kind, concurrency=policy.current, phase=phase, reason=policy.reason,
                            previous_concurrency=last_recorded_concurrency, not_before=policy.not_before,
                            in_flight=len(active), task_id=row["id"] if row else None)
                last_recorded_concurrency = policy.current
            if on_event is not None:
                if active and policy.paused:
                    snapshot = {**snapshot, "state": "pausing"}
                event = {"type": kind, "scheduler": snapshot, "counts": dict(+counts)}
                if row is not None:
                    event.update(task=row["id"], state=public_row(row))
                if message is not None:
                    event["message"] = message
                on_event(event)

        def queue_retry(task_id):
            nonlocal retry_order
            if task_id not in tasks:
                return False
            row = rows[task_id]
            if row["state"] == "retry_pending":
                return True
            if row.get("retry_count", 0) >= max_retries or not retry_safe(task_id, row):
                return False
            retry_order += 1
            pending.append(tasks[task_id])
            row = set_state(tasks[task_id], "retry_pending", **retry_queue_details(row, retry_order))
            retry_candidates.pop(task_id, None)
            publish("retry_queued", row=row)
            return True

        def read_retries(*, close=False, close_if_idle=False):
            nonlocal auto, max_retries
            if retry_inbox is None:
                return True
            auto, max_retries, commands, closed = retry_inbox._read(
                close=close, close_if_idle=(auto, max_retries) if close_if_idle else None,
            )
            for command in commands:
                for task_id in dict.fromkeys(command):
                    if not queue_retry(task_id):
                        publish("retry_rejected", message=f"{task_id} 不符合安全重试条件或已达重试次数上限")
            if auto:
                for task_id, checked_limit in tuple(retry_candidates.items()):
                    if checked_limit != max_retries:
                        retry_candidates[task_id] = max_retries
                        queue_retry(task_id)
            return closed

        if not stop_event.is_set() and (pending or retry_inbox is not None):
            if resume_concurrency is not None:
                target = min(resume_concurrency, policy.limit)
                if target != policy.current:
                    policy.current = target
                    policy.uncertain()
            policy.resume_manual()
            shared_deadline = gateway_cooldown_deadline(endpoint) if workbench else 0
            if max(shared_deadline, policy.not_before) > time.time() and policy.state != "cooldown":
                policy.not_before = max(shared_deadline, policy.not_before)
                policy.state, policy.reason = "cooldown", "rate_limit"
            elif shared_deadline > policy.not_before and policy.state == "cooldown":
                policy.not_before = shared_deadline
            elif policy.state != "cooldown":
                policy.state, policy.reason = "running", None
        started = time.perf_counter()
        trace = TimingLog(batch.folder, batch_dir=getattr(batch, "batch_dir", None),
                          run_id=getattr(batch, "run_id", None), previously=rows.values())
        phase = "cooldown" if policy.state == "cooldown" else "active"
        trace.start(concurrency=policy.current, phase=phase, reason=policy.reason,
                    not_before=policy.not_before, configured_limit=policy.limit)
        publish("started", persist=True)
        with ThreadPoolExecutor(max_workers=policy.limit) as pool:
            while True:
                read_retries()
                if stop_event.is_set() and policy.reason != "manual":
                    policy.pause_manual()
                    publish("pausing" if active else "paused", persist=True)
                if not active:
                    if policy.state == "paused":
                        read_retries(close=True)
                        break
                    if not pending:
                        closed = read_retries(close_if_idle=True)
                        if not pending:
                            if not closed:
                                continue
                            policy.state, policy.reason = (
                                ("paused", PARAMETER_REJECTED) if parameter_halt.held else ("finished", None))
                            # 即使此运行没有待发项，同一网关的下一次重跑仍须等待。
                            break
                    if policy.state == "cooldown":
                        if not reported_cooldown:
                            publish("cooldown", persist=True)
                            reported_cooldown = True
                        remaining = policy.not_before - time.time()
                        if remaining > 0:
                            stop_event.wait(min(remaining, 0.1 if retry_inbox is not None else 5))
                            trace.heartbeat(concurrency=policy.current)
                            continue
                        if stop_event.is_set():
                            continue
                        policy.clear_pause()
                        reported_cooldown = False
                        escalated_in_round = False
                        halted.clear()
                        publish("resumed", persist=True)
                while pending and not policy.paused and len(active) < policy.current and can_send():
                    if any(future.done() for future in active):
                        break
                    task, signature = parameter_halt.next_task(pending)
                    if task is None:
                        break
                    previous = rows[task["id"]]
                    retry = previous["state"] == "retry_pending"
                    retry_count = previous.get("retry_count", 0)
                    if retry:
                        original = {**previous, "state": "uncertain"}
                        # 次数上限在入队时检查；续跑只复核这一已批准尝试的安全性。
                        if not retry_safe(task["id"], original):
                            row = set_state(task, "uncertain", **retry_queue_details(original))
                            publish("retry_rejected", row=row, message=f"{task['id']} 不再符合安全重试条件")
                            continue
                    details = {"retry_count": retry_count} if "retry_count" in previous else {}
                    row = set_state(task, "sending", **details)

                    def count_retry(task=task, retry_count=retry_count):
                        batch.set(task, "sending", retry_count=retry_count + 1)

                    attempt = trace.dispatch(task["id"], policy.current, len(active) + 1)
                    future = pool.submit(
                        submit, batch, task, endpoint, api_key,
                        can_send=lambda sig=signature: can_send() and parameter_halt.allows(sig),
                        on_halt=halted.set, on_parameter_halt=parameter_halt.reject,
                        timing=trace, attempt=attempt, before_send=count_retry if retry else None,
                    )
                    active[future] = (task, attempt, previous if retry else None)
                    used_cap = max(used_cap, policy.current)
                    publish("submitted", row=row)
                if not active:
                    continue
                completed, _ = wait(active, timeout=0.1, return_when=FIRST_COMPLETED)
                trace.heartbeat(concurrency=policy.current)
                # 以请求完成顺序判断连续成功或异常，而非 future 集合的迭代顺序。
                results = [(*active.pop(future), *future.result()) for future in completed]
                results.sort(key=lambda result: result[4].get("_timing", (0, 0, 0))[2])
                for task, attempt, retry, state, details, halt in results:
                    timing = details.pop("_timing", None)
                    if retry is not None:
                        if state == "pending":
                            state, details = "retry_pending", retry_queue_details(retry, retry["retry_order"])
                        elif state == "blocked":
                            state, details = "uncertain", retry_queue_details(retry)
                        else:
                            details["retry_count"] = retry.get("retry_count", 0) + (timing is not None)
                    if timing is not None:
                        details["elapsed_seconds"] = round(timing[2] - timing[0], 3)
                        samples.append((timing, state, details))
                    kind = "completed"
                    if state == "pending":
                        pending.appendleft(task)
                    elif state == "retry_pending":
                        index = next((i for i, item in enumerate(pending)
                                      if rows[item["id"]].get("retry_order", 0) > details["retry_order"]), len(pending))
                        pending.insert(index, task)
                    elif halt and halt[0] == "rate_limit":
                        manual = policy.reason == "manual" or stop_event.is_set()
                        auth = policy.reason == "auth"
                        decision = policy.rate_limited(halt[1], explicit=details.get("rate_limit_explicit", False),
                                                       can_escalate=not escalated_in_round)
                        if workbench and policy.not_before > time.time():
                            with _gateway_guard:
                                _gateway_cooldowns[key] = max(policy.not_before, _gateway_cooldowns.get(key, 0))
                        escalated_in_round |= decision["escalated"]
                        if manual:
                            policy.pause_manual()
                        elif auth:
                            policy.state, policy.reason = "paused", "auth"
                        kind = "rate_limited"
                        write_json(batch.adaptive_policy, policy.snapshot())
                    elif halt and halt[0] == "auth":
                        policy.uncertain()
                        if policy.reason != "manual":
                            policy.state, policy.reason = "paused", "auth"
                            kind = "auth"
                    elif halt and halt[0] == PARAMETER_REJECTED:
                        policy.uncertain()
                        kind = PARAMETER_REJECTED
                    elif state == "done":
                        if not policy.paused and can_send() and policy.success(pending=bool(pending)):
                            kind = "increased"
                    elif not policy.paused:
                        if (details.get("http_status", 0) >= 500
                                or details.get("reason") == "no_confirmed_response"):
                            if policy.service_error():
                                halted.set()
                                kind = "service_errors"
                        else:
                            policy.uncertain()
                    if stop_event.is_set():
                        policy.pause_manual()
                    row = set_state(task, state, **details)
                    trace.result(attempt, state, details)
                    if retry_inbox is not None and is_explicit_rate_limit(row):
                        retry_candidates[row["id"]] = None
                    publish(kind, row=row, persist=True)
        if samples:
            summary = performance_summary(samples, configured=plan["concurrency"], cap=used_cap,
                                          elapsed=time.perf_counter() - started)
            write_json(batch.performance, summary)
        publish(policy.state, persist=True)
        trace.finish(policy.state, concurrency=policy.current, reason=policy.reason, not_before=policy.not_before)
        return _adaptive_report(batch, (public_row(row) for row in rows.values()), policy)
    finally:
        with _gateway_guard:
            _active_gateways.discard(key)


def schedule(batch, plan, api_key, *, adaptive=False, stop_event=None, on_event=None, gateway_cap=None,
             resume_concurrency=None, retry_inbox=None):
    if resume_concurrency is not None and (not adaptive or not valid_int(resume_concurrency, 1, MAX_CONCURRENCY)):
        raise ValueError(f"恢复并发须为 1–{MAX_CONCURRENCY}")
    if not adaptive:
        return _fixed_schedule(batch, plan, api_key)
    with batch_lock(batch.folder):
        return _adaptive_schedule(batch, plan, api_key, stop_event=stop_event,
                                  on_event=on_event, gateway_cap=gateway_cap, resume_concurrency=resume_concurrency,
                                  retry_inbox=retry_inbox)
