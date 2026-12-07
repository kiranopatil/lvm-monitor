"""The check pipeline: collect, evaluate, notify, persist."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from .collect import collect_all
from .config import Config
from .evaluate import evaluate_report
from .messages import format_event_title
from .notify import deliver_events
from .state import StateError, apply_reports, load_state, new_state, quarantine_state, save_state
from .util import LockTimeout, file_lock


class CheckBusy(Exception):
    """Another process is already running a check."""


@dataclass
class CheckResult:
    state: dict
    reports: list[dict]
    events: list[dict]
    exit_code: int
    duration_seconds: float
    state_error: str | None = None
    delivery: dict = field(default_factory=dict)
    metrics: dict = field(default_factory=dict)


def exit_code_for(reports: list[dict]) -> int:
    code = 0
    for report in reports:
        if not report.get("ok") or report.get("status") == "critical":
            return 2
        if report.get("status") == "warning":
            code = 1
    return code


def run_check(
    cfg: Config,
    host_names: list[str] | None = None,
    *,
    notify: bool = True,
    logger=None,
    lock_timeout: float | None = None,
) -> CheckResult:
    """Run a check while holding the cross-process state lock.

    The lock covers the whole read/collect/evaluate/notify/write cycle so a
    systemd timer, the dashboard scheduler and a manual check cannot race and
    overwrite each other's state. ``lock_timeout=0`` fails immediately when
    another check is already running.
    """
    timeout = cfg.lock_timeout if lock_timeout is None else lock_timeout
    try:
        with file_lock(cfg.state_file, timeout=timeout):
            return _run_check_locked(
                cfg, host_names, notify=notify, logger=logger
            )
    except LockTimeout as exc:
        raise CheckBusy(str(exc)) from exc


def _run_check_locked(
    cfg: Config,
    host_names: list[str] | None,
    *,
    notify: bool,
    logger,
) -> CheckResult:
    started = time.monotonic()
    state_error = None
    metrics: dict[str, float | int] = {}

    load_started = time.monotonic()
    try:
        state = load_state(cfg.state_file)
    except StateError as exc:
        state_error = str(exc)
        if logger:
            logger.error("%s (starting a fresh state file)", exc)
        backup = quarantine_state(cfg.state_file)
        if backup and logger:
            logger.error("previous state moved to %s", backup)
        state = new_state()
    metrics["state_load_seconds"] = round(time.monotonic() - load_started, 3)

    collect_started = time.monotonic()
    reports = collect_all(cfg, host_names)
    metrics["collect_seconds"] = round(time.monotonic() - collect_started, 3)

    evaluate_started = time.monotonic()
    for report in reports:
        evaluate_report(report, cfg)
    metrics["evaluate_seconds"] = round(time.monotonic() - evaluate_started, 3)

    apply_started = time.monotonic()
    events = apply_reports(state, reports, cfg, full_scan=not host_names)
    metrics["state_apply_seconds"] = round(time.monotonic() - apply_started, 3)

    if logger:
        for report in reports:
            if not report.get("ok"):
                logger.error("host %s: %s", report["name"], report.get("error") or "unreachable")
            else:
                logger.info(
                    "host %s: %s (%d volume(s))",
                    report["name"],
                    report.get("status", "unknown"),
                    len(report.get("volumes") or {}),
                )
        for event in events:
            logger.info("%s - %s", format_event_title(event), event.get("summary", ""))
        summary = summarise_reports(reports)
        logger.info(
            "check complete: %d host(s), %d volume(s), %d warning, %d critical, %d event(s)",
            summary["hosts"],
            summary["volumes"],
            summary["warning"],
            summary["critical"],
            len(events),
        )

    delivery = {}
    notify_started = time.monotonic()
    if events and notify:
        delivery = deliver_events(events, cfg, logger=logger)
    metrics["notify_seconds"] = round(time.monotonic() - notify_started, 3)

    history = list(state.get("history") or [])
    history.extend(events)
    state["history"] = history[-cfg.history_size :]
    state["duration_seconds"] = round(time.monotonic() - started, 2)
    metrics["events"] = len(events)
    metrics["hosts"] = len(reports)
    metrics["volumes"] = sum(len(report.get("volumes") or {}) for report in reports)
    metrics["total_seconds"] = round(time.monotonic() - started, 3)
    state["metrics"] = metrics

    save_started = time.monotonic()
    save_state(cfg.state_file, state)
    metrics["save_seconds"] = round(time.monotonic() - save_started, 3)
    metrics["total_seconds"] = round(time.monotonic() - started, 3)
    state["metrics"] = metrics
    if logger:
        logger.info(
            "check metrics: collect=%.3fs evaluate=%.3fs apply=%.3fs "
            "notify=%.3fs save=%.3fs total=%.3fs",
            metrics["collect_seconds"],
            metrics["evaluate_seconds"],
            metrics["state_apply_seconds"],
            metrics["notify_seconds"],
            metrics["save_seconds"],
            metrics["total_seconds"],
        )

    exit_code = 0
    for report in reports:
        if not report.get("ok"):
            exit_code = 2
            break
        if report.get("status") == "critical":
            exit_code = 2
        elif report.get("status") == "warning" and exit_code < 1:
            exit_code = 1

    return CheckResult(
        state=state,
        reports=reports,
        events=events,
        exit_code=exit_code,
        duration_seconds=round(time.monotonic() - started, 2),
        state_error=state_error,
        delivery=delivery,
        metrics=metrics,
    )


def summarise_reports(reports: list[dict]) -> dict:
    counts = {"hosts": len(reports), "hosts_ok": 0, "volumes": 0, "ok": 0, "warning": 0, "critical": 0}
    for report in reports:
        if report.get("ok"):
            counts["hosts_ok"] += 1
        for volume in (report.get("volumes") or {}).values():
            counts["volumes"] += 1
            status = volume.get("status", "ok")
            if status in counts:
                counts[status] += 1
    return counts
