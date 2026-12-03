"""按本地核查结果执行可停止的自动重跑。"""

from pathlib import Path
from threading import Event
import time

from .manifest import valid_int
from .submission import run_status
from .uncertain_review import (
    AutoRetryCooldown, execute_uncertain_retry, preview_uncertain_retry, retry_cooldown_deadline, review_uncertain,
)
from .workbench import _checked, batch_operation


DEFAULT_ROUNDS = 3
MAX_ROUNDS = 100


def _wait_for_gateway(deadline, status, round_number, stop, on_event):
    remaining = deadline - time.time()
    if remaining > 0 and not stop.is_set():
        if on_event is not None:
            scheduler = {**status["scheduler"], "state": "cooldown", "not_before": deadline, "reason": "rate_limit"}
            on_event({"type": "auto_retry_cooldown", "run_id": status["run_id"], "round": round_number,
                      "scheduler": scheduler, "counts": status["counts"]})
        while not stop.is_set() and (remaining := deadline - time.time()) > 0:
            stop.wait(min(remaining, 60))


def execute_auto_retry(batch_dir, run_id, gateway, *, max_rounds=DEFAULT_ROUNDS,
                       selected_ids=None, stop_event=None, on_event=None):
    """每轮核查本地回图，再从上轮明确失败项建立一个独立的重跑运行。"""
    if not valid_int(max_rounds, 1, MAX_ROUNDS):
        raise ValueError(f"自动重跑轮数须为 1–{MAX_ROUNDS}")
    batch_dir = _checked(Path(batch_dir))
    stop = stop_event if stop_event is not None else Event()
    source, ids = run_id, selected_ids
    run_ids, reports = [], []
    while not stop.is_set() and len(run_ids) < max_rounds:
        report = review_uncertain(batch_dir, source, ids)
        reports.append(report)
        selected = [row["id"] for row in report["rows"] if row["retryable"]]
        if not selected or stop.is_set():
            break
        status = run_status(batch_dir, source)
        number = len(run_ids) + 1
        with batch_operation(batch_dir):
            deadline = retry_cooldown_deadline(batch_dir, source, gateway.endpoint)
        _wait_for_gateway(deadline, status, number, stop, on_event)
        if stop.is_set():
            break
        preview = preview_uncertain_retry(batch_dir, source, selected, gateway, auto_retry=True)

        def on_round_event(event):
            if on_event is not None:
                on_event({**event, "auto_retry_round": number, "auto_retry_max_rounds": max_rounds})

        try:
            result = execute_uncertain_retry(batch_dir, preview, gateway, stop_event=stop,
                                             on_event=on_round_event, auto_retry=True)
        except AutoRetryCooldown as exc:
            # 等待期间另一个提交可能延长冷却；重新核查，但不消耗轮数。
            _wait_for_gateway(exc.deadline, status, number, stop, on_event)
            continue
        child = result.get("run_id")
        if not child:
            break
        run_ids.append(child)
        source, ids = child, None
        if result["scheduler"].get("reason") in ("auth", "parameter_rejected", "service_errors"):
            break
    status = run_status(batch_dir, source)
    return {"source_run_id": run_id, "run_ids": run_ids, "rounds": len(run_ids),
            "stopped": stop.is_set(), "reports": reports, "status": status}
