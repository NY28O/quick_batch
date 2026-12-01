"""持久记录请求证据与批次计时。网关内排队、推理等阶段无法从 HTTP 耗时推定。"""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile
from threading import Lock
import time
import uuid


_JOURNAL = "timing-events.jsonl"
_SUMMARY = "timing.json"
_RUN_ID = re.compile("[0-9a-f]{32}")
_PHASES = ("active", "paused", "cooldown", "unobserved")
_RESULT_FIELDS = ("reason", "http_status", "provider_request_id", "expected_images")
_COUNTS = ("session_count", "interrupted_sessions", "completed_requests", "failed_requests",
           "uncertain_requests", "in_flight_requests", "blocked_requests", "rate_limit_events",
           "output_images", "partial_output_images", "timed_output_images", "successful_request_seconds")
AVERAGE_BASIS = "成功请求从本地派发到处理完成的总秒数 ÷ 这些请求实际保存的图片数；并发请求各自计时。"


def _iso(value):
    if value is not None:
        return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return None


def _epoch(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _events(run):
    try:
        data = (run / _JOURNAL).read_bytes()
    except FileNotFoundError:
        return []
    lines = data.split(b"\n")
    # 正在写入或进程被终止时，末尾可能只写了一部分。未提交的末行没有证据效力。
    return [json.loads(line) for line in lines[:-1] if line]


def _unmeasured():
    return {key: None for key in (
        "started_at", "ended_at", "observed_at", "elapsed_seconds", "last_session_ended_at",
        "avg_image_seconds", *(f"{phase}_seconds" for phase in _PHASES),
    )}


def _legacy(run):
    try:
        with (run / "performance.json").open(encoding="utf-8") as handle:
            performance = json.load(handle)
        if not isinstance(performance, dict):
            performance = None
    except (FileNotFoundError, ValueError):
        performance = None
    if performance is None and not any((run / name).is_file() for name in ("run.json", "snapshot.json")):
        return None
    return {**_unmeasured(), "run_id": run.name,
            "coverage": "legacy" if performance is not None else "missing",
            "legacy_performance": performance, "timed_output_images": 0}


def _write_summary(folder, doc):
    fd, temporary = tempfile.mkstemp(prefix=".timing-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(doc, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, folder / _SUMMARY)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _saved(row):
    outputs = row.get("outputs")
    return len(outputs) if isinstance(outputs, list) else row.get("saved_images", 0)


def _result_fields(row):
    return {**{name: row[name] for name in _RESULT_FIELDS if name in row}, "saved_images": _saved(row)}


class TimingLog:
    """每次调度调用创建一段新会话。调用方持有运行锁，工作线程共享同一实例。"""

    def __init__(self, run_dir, *, batch_dir=None, run_id=None, previously=(),
                 wall_clock=None, monotonic=None):
        self.run_dir = Path(run_dir)
        self.batch_dir = Path(batch_dir) if batch_dir is not None else None
        self.run_id = run_id
        self.previously = previously
        self.wall_clock = wall_clock or time.time
        self.monotonic = monotonic or time.perf_counter
        self.session = uuid.uuid4().hex
        self.lock = Lock()
        self.last_event = None

    def _append(self, kind, **details):
        with self.lock:
            offset = max(0, self.monotonic() - self.started)
            record = {"session": self.session, "at": self.wall_started + offset, "offset": offset,
                      "event": kind, **details}
            data = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            with (self.run_dir / _JOURNAL).open("ab") as handle:
                handle.write((data + "\n").encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            self.last_event = offset

    def start(self, *, concurrency, phase="active", reason=None, not_before=None, configured_limit=None):
        log = self.run_dir / _JOURNAL
        if log.exists():
            with log.open("r+b") as handle:
                data = handle.read()
                if data and data[-1:] != b"\n":
                    handle.truncate(data.rfind(b"\n") + 1)
        baseline = [{"task_id": row["id"], "state": row["state"], **_result_fields(row)}
                    for row in self.previously if row["state"] in ("done", "failed", "uncertain")]
        self.wall_started, self.started = self.wall_clock(), self.monotonic()
        self._append("start", concurrency=concurrency, phase=phase, reason=reason, not_before=not_before,
                     configured_limit=configured_limit, run_id=self.run_id, baseline=baseline)
        self.checkpoint()

    def state(self, event, *, concurrency, reason=None, phase=None, not_before=None, **details):
        self._append(event, concurrency=concurrency, reason=reason, phase=phase,
                     not_before=not_before, **details)

    def heartbeat(self, *, concurrency):
        if self.monotonic() - self.started - self.last_event >= 5:
            self.state("heartbeat", concurrency=concurrency)

    def dispatch(self, task_id, concurrency, in_flight):
        attempt = uuid.uuid4().hex
        self._append("dispatched", attempt=attempt, task_id=task_id, concurrency=concurrency, in_flight=in_flight)
        return attempt

    def request(self, attempt, event):
        self._append(event, attempt=attempt)

    def result(self, attempt, state, details):
        self._append("result", attempt=attempt, state=state, **_result_fields(details))

    def finish(self, state, *, concurrency, reason=None, not_before=None):
        self._append("finish", state=state, concurrency=concurrency, reason=reason, not_before=not_before)
        self.checkpoint()

    def checkpoint(self):
        _write_summary(self.run_dir, read_run_timing(self.run_dir))
        if self.batch_dir is not None:
            _write_summary(self.batch_dir, read_batch_timing(self.batch_dir))


def _add_gap(totals, previous, following):
    time_passed = max(0, following["at"] - previous["at"])
    if previous["event"] != "finish":
        totals["unobserved"] += time_passed
    elif previous.get("state") == "cooldown":
        deadline = previous.get("not_before") or previous["at"]
        cooldown = min(time_passed, max(0, deadline - previous["at"]))
        totals["cooldown"] += cooldown
        totals["paused"] += time_passed - cooldown
    elif previous.get("state") == "paused":
        totals["paused"] += time_passed
    else:
        totals["unobserved"] += time_passed


def _request_summary(row):
    events = row["events"]
    begin, end = events["dispatched"], events.get("result")

    def duration(first, last):
        if first in events and last in events:
            return events[last]["offset"] - events[first]["offset"]
        return None

    return {
        "task_id": begin["task_id"], "attempt": begin["attempt"], "session": begin["session"],
        "state": row.get("state", "in_flight"), "reason": row.get("reason"),
        "started_at": _iso(begin["at"]), "ended_at": _iso(end["at"]) if end else None,
        "timestamps": {key: _iso(event["at"]) for key, event in events.items()},
        "elapsed_seconds": duration("dispatched", "result"),
        "queue_seconds": duration("dispatched", "preparing"),
        "preparation_seconds": duration("preparing", "http_started"),
        "http_seconds": duration("http_started", "http_ended"),
        "processing_seconds": duration("http_ended", "outputs_finished"),
        "concurrency": begin["concurrency"], "in_flight_at_dispatch": begin["in_flight"],
        **_result_fields(row),
    }


def _peak_http(attempts, session_ends):
    windows = defaultdict(list)
    for attempt in attempts.values():
        events = attempt["events"]
        start = events.get("http_started")
        if start is not None:
            end = events.get("http_ended", session_ends[start["session"]])
            if end["offset"] > start["offset"]:
                windows[start["session"]].extend(((start["offset"], 1), (end["offset"], -1)))
    peak = 0
    for events in windows.values():
        in_flight = 0
        for _, change in sorted(events):
            in_flight += change
            peak = max(peak, in_flight)
    return peak


def read_run_timing(run_dir):
    """重建逐事件摘要；旧版指标单列。没有运行或旧指标时返回 None。"""
    run = Path(run_dir)
    events = _events(run)
    if not events:
        return _legacy(run)
    totals, sessions, attempts, latest = Counter(), {}, {}, {}
    previous = None
    for event in events:
        kind, session = event["event"], event["session"]
        if kind == "start":
            if previous:
                _add_gap(totals, previous, event)
            sessions[session] = {"start": event, "phase": event["phase"], "last": event, "totals": Counter()}
            for result in event["baseline"]:
                task_id = result["task_id"]
                current = latest.get(task_id)
                if current is None or "result" not in current.get("events", {}):
                    if current is not None and "events" in current:
                        current.update(result)
                    else:
                        latest[task_id] = result
        else:
            target = sessions[session]
            duration = event["offset"] - target["last"]["offset"]
            totals[target["phase"]] += duration
            target["totals"][target["phase"]] += duration
            if event.get("phase"):
                target["phase"] = event["phase"]
            target["last"] = event
        if kind == "dispatched":
            record = {"events": {kind: event}}
            attempts[event["attempt"]] = record
            latest[event["task_id"]] = record
        elif event.get("attempt"):
            record = attempts[event["attempt"]]
            record["events"][kind] = event
            if kind == "result":
                record.update(state=event["state"], **_result_fields(event))
        previous = event

    ended = previous["at"] if previous.get("state") == "finished" and previous["event"] == "finish" else None
    results = list(latest.values())
    counts = Counter(result.get("state", "in_flight") for result in results)
    success = [result for result in results if result.get("state") == "done"]
    timed = [_request_summary(result) for result in success if "result" in result.get("events", {})]
    image_seconds = sum(row["elapsed_seconds"] for row in timed)
    images, timed_images = sum(_saved(result) for result in results), sum(_saved(row) for row in timed)
    starts = [part["start"] for part in sessions.values()]
    ends = [part["last"] for part in sessions.values()]
    last_finished = next((event["at"] for event in reversed(ends) if event["event"] == "finish"), None)
    session_rows = [{
        "id": key, "started_at": _iso(part["start"]["at"]), "observed_at": _iso(part["last"]["at"]),
        "ended_at": _iso(part["last"]["at"]) if part["last"]["event"] == "finish" else None,
        "state": part["last"].get("state") if part["last"]["event"] == "finish" else
        ("interrupted" if key != previous["session"] else "open"),
        **{f"{phase}_seconds": part["totals"][phase] for phase in _PHASES},
    } for key, part in sessions.items()]
    return {
        "coverage": "partial" if starts[0]["baseline"] else "timed",
        "legacy_performance": None,
        "run_id": starts[0].get("run_id"),
        "started_at": _iso(starts[0]["at"]), "observed_at": _iso(previous["at"]), "ended_at": _iso(ended),
        "last_session_ended_at": _iso(last_finished), "elapsed_seconds": sum(totals.values()),
        **{f"{phase}_seconds": totals[phase] for phase in _PHASES},
        "session_count": len(sessions),
        "interrupted_sessions": sum(row["state"] == "interrupted" for row in session_rows),
        "completed_requests": counts["done"], "failed_requests": counts["failed"],
        "uncertain_requests": counts["uncertain"], "in_flight_requests": counts["in_flight"],
        "blocked_requests": counts["blocked"], "rate_limit_events": sum(e["event"] == "rate_limited" for e in events),
        "output_images": images, "partial_output_images": images - sum(_saved(row) for row in success),
        "timed_output_images": timed_images, "successful_request_seconds": image_seconds,
        "avg_image_seconds": image_seconds / timed_images if timed_images else None,
        "avg_image_basis": AVERAGE_BASIS,
        "configured_peak_concurrency": max(event.get("concurrency", 0) for event in events),
        "peak_http_requests": _peak_http(attempts, {event["session"]: event for event in ends}),
        "sessions": session_rows, "requests": [_request_summary(row) for row in attempts.values()],
    }


def read_batch_timing(batch_dir):
    """候选批次跨所有已记录运行的摘要；批次没有计时时返回 None。"""
    folder = Path(batch_dir) / "runs"
    if not folder.is_dir():
        return None
    all_runs = [timing for path in folder.iterdir() if _RUN_ID.fullmatch(path.name) and path.is_dir()
                and (timing := read_run_timing(path)) is not None]
    if not all_runs:
        return None
    runs = [row for row in all_runs if row["started_at"] is not None]
    coverage = {
        "run_count": len(all_runs), "timed_run_count": len(runs),
        "legacy_run_count": sum(row["coverage"] == "legacy" for row in all_runs),
        "missing_run_count": sum(row["coverage"] == "missing" for row in all_runs),
    }
    history = [{key: row[key] for key in ("run_id", "started_at", "observed_at", "ended_at",
                                         "active_seconds", "elapsed_seconds", "avg_image_seconds",
                                         "coverage", "legacy_performance")}
               for row in sorted(all_runs, key=lambda row: (row["started_at"] or "", row["run_id"] or ""))]
    if not runs:
        return {**_unmeasured(), **coverage, "runs": history, "timed_output_images": 0,
                "coverage": "legacy" if coverage["legacy_run_count"] else "missing"}
    runs.sort(key=lambda row: row["started_at"])
    started = runs[0]["started_at"]
    observed = max(row["observed_at"] for row in runs)
    elapsed = max(0, _epoch(observed) - _epoch(started))
    sums = {key: sum(row[key] for row in runs) for key in (
        *(f"{phase}_seconds" for phase in _PHASES), *_COUNTS)}
    idle = max(0, elapsed - sum(sums[f"{phase}_seconds"] for phase in _PHASES))
    images = sums["timed_output_images"]
    return {
        "started_at": started, "observed_at": observed, "elapsed_seconds": elapsed,
        "ended_at": max(row["ended_at"] for row in runs)
        if len(runs) == len(all_runs) and all(row["ended_at"] for row in runs) else None,
        "last_session_ended_at": max((row["last_session_ended_at"] for row in runs
                                      if row["last_session_ended_at"]), default=None),
        "idle_seconds": idle, **coverage, **sums,
        "coverage": "timed" if all(row["coverage"] == "timed" for row in all_runs) else "partial",
        "avg_image_seconds": sums["successful_request_seconds"] / images if images else None,
        "avg_image_basis": AVERAGE_BASIS,
        "configured_peak_concurrency": max(row["configured_peak_concurrency"] for row in runs),
        "peak_http_requests": max(row["peak_http_requests"] for row in runs),
        "runs": history,
    }
