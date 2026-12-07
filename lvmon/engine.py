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


@dataclass
class CheckResult:
    state: dict
    reports: list[dict]
    events: list[dict]
    exit_code: int
    duration_seconds: float
    state_error: str | None = None
    delivery: dict = field(default_factory=dict)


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
) -> CheckResult:
    started = time.monotonic()
    state_error = None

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

    reports = collect_all(cfg, host_names)
    for report in reports:
        evaluate_report(report, cfg)

    events = apply_reports(state, reports, cfg, full_scan=not host_names)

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
    if events and notify:
        delivery = deliver_events(events, cfg, logger=logger)

    history = list(state.get("history") or [])
    history.extend(events)
    state["history"] = history[-cfg.history_size :]
    state["duration_seconds"] = round(time.monotonic() - started, 2)
    save_state(cfg.state_file, state)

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
