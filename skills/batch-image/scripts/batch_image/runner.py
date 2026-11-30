"""请求状态、批次锁和限并发调度。"""

from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import timezone
from email.utils import parsedate_to_datetime
import hashlib
import hmac
import math
import os
from pathlib import Path
import re
import statistics
import tempfile
import time

from . import provider
from .manifest import canonical, read_json, read_source, sha, valid_int

VALID_STATES = {"pending", "sending", "done", "failed", "uncertain", "blocked"}
SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")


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
def batch_lock(batch):
    # 锁由操作系统随进程退出释放。不要删除锁文件。
    with (batch / ".lock").open("a+b") as stream:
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


def submit(batch, task, endpoint, api_key):
    try:
        prepared = make_request(task)
    except (OSError, TypeError, ValueError):
        return "blocked", {"reason": "input_unavailable_or_changed"}, None

    started = time.perf_counter()
    try:
        response = provider.send(endpoint, api_key, prepared, 180)
    except (OSError, ValueError):
        http_end = time.perf_counter()
        outcome = "uncertain", {"reason": "no_confirmed_response"}, None
    else:
        http_end = time.perf_counter()
        outcome = process_response(batch, task, response, api_key)
    outcome[1]["_timing"] = (started, http_end, time.perf_counter())
    return outcome


def process_response(batch, task, response, api_key):
    result = {"http_status": response.status}
    request_id = response.request_id
    if request_id and SAFE_REQUEST_ID.fullmatch(request_id) and api_key not in request_id:
        result["provider_request_id"] = request_id
    if response.status == 429:
        return "uncertain", {**result, "reason": "rate_limited"}, ("rate_limit", response.retry_after)
    if not 200 <= response.status < 300:
        halt = ("auth", None) if response.status in (401, 403) else None
        if response.status in (400, 401, 403, 404, 413, 415, 422):
            return "failed", {**result, "reason": "request_rejected"}, halt
        return "uncertain", {**result, "reason": "unexpected_http_status"}, halt

    expected = task["params"].get("n", 1)
    try:
        received, invalid = provider.decode_results(response.body)
    except (TypeError, ValueError):
        return "uncertain", {**result, "reason": "unsupported_image_response"}, None

    saved = []
    try:
        if received:
            dest = batch.images / task["id"]
            dest.mkdir(exist_ok=False)
            for index, ext, data in received:
                image = dest / f"{index:03d}.{ext}"
                with image.open("xb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                saved.append({"path": image.relative_to(batch.folder).as_posix(),
                              "sha256": hashlib.sha256(data).hexdigest()})
    except OSError:
        return "uncertain", {**result, "reason": "output_io_error", "outputs": saved}, None
    result["outputs"] = saved
    result["expected_images"] = expected
    result["saved_images"] = len(saved)
    if invalid or len(saved) != expected:
        if invalid:
            result["invalid_output_indices"] = invalid
        return "uncertain", {**result, "reason": "output_count_or_format_mismatch"}, None
    return "done", result, None


def retry_wait(value):
    if value:
        if value.isascii() and value.isdecimal() and len(value) <= 12:
            return int(value)
        try:
            parsed = parsedate_to_datetime(value)
            return max(0, parsed.replace(tzinfo=timezone.utc).timestamp() - time.time()) if parsed.tzinfo is None else max(0, parsed.timestamp() - time.time())
        except (ValueError, OverflowError, TypeError):
            pass
    return 15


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


def schedule(batch, plan, api_key):
    pending = deque()
    for task in plan["requests"]:
        state = batch.get(task)["state"]
        if state == "sending":
            batch.set(task, "uncertain", reason="previous_process_interrupted")
        elif state in ("pending", "blocked"):
            pending.append(task)
    cap, deadline = batch.limits(plan)
    if not pending or deadline > time.time():
        return batch.status(plan)

    stopping = False
    active = {}
    samples = []
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=cap) as pool:
        while active or (pending and not stopping):
            while pending and not stopping and len(active) < cap:
                if any(f.done() for f in active):
                    break
                task = pending.popleft()
                batch.set(task, "sending")
                active[pool.submit(submit, batch, task, plan["endpoint"], api_key)] = task
            completed, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in completed:
                task = active.pop(future)
                state, details, halt = future.result()
                if halt:
                    stopping = True
                    if halt[0] == "rate_limit":
                        deadline = max(deadline, time.time() + retry_wait(halt[1]))
                        # 同一轮收到多条 429 只减半一次，不重发任何接单状态不明的请求。
                        write_json(batch.cooldown, {"not_before": deadline, "concurrency": max(1, cap // 2)})
                timing = details.pop("_timing", None)
                if timing is not None:
                    details["elapsed_seconds"] = round(timing[2] - timing[0], 3)
                    samples.append((timing, state, details))
                batch.set(task, state, **details)
    if samples:
        summary = performance_summary(samples, configured=plan["concurrency"], cap=cap,
                                      elapsed=time.perf_counter() - started)
        write_json(batch.performance, summary)
    return batch.status(plan)
