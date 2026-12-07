"""Persistent state, alert de-duplication and recovery detection."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

from .config import Config
from .messages import snapshot_volume
from .util import atomic_write, parse_iso, to_iso, utcnow


class StateError(Exception):
    pass


def new_state() -> dict:
    return {
        "version": 1,
        "generated_at": None,
        "last_check": None,
        "hosts": {},
        "history": [],
    }


def load_state(path: Path) -> dict:
    if not path.is_file():
        return new_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StateError(f"cannot read state file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise StateError(f"state file {path} does not contain a JSON object")
    state = new_state()
    state.update(data)
    if not isinstance(state.get("hosts"), dict):
        state["hosts"] = {}
    if not isinstance(state.get("history"), list):
        state["history"] = []
    return state


def save_state(path: Path, state: dict) -> None:
    atomic_write(path, json.dumps(state, indent=2, sort_keys=False) + "\n", mode=0o600)


def quarantine_state(path: Path) -> Path | None:
    if not path.is_file():
        return None
    backup = path.with_name(f"{path.name}.corrupt-{int(utcnow().timestamp())}")
    try:
        os.replace(path, backup)
    except OSError:
        return None
    return backup


def _due(last_alert_at: str | None, now, seconds: float) -> bool:
    if not last_alert_at:
        return True
    moment = parse_iso(last_alert_at)
    if moment is None:
        return True
    return (now - moment).total_seconds() >= seconds


def _event(
    *,
    now,
    host: dict,
    volume: dict | None,
    event_type: str,
    severity: str,
    previous: str,
    summary: str,
    error: str | None = None,
) -> dict:
    details = snapshot_volume(volume) if volume else None
    return {
        "time": to_iso(now),
        "epoch": int(now.timestamp()),
        "host": host["name"],
        "target": host.get("target"),
        "volume": volume.get("key") if volume else None,
        "type": event_type,
        "severity": severity,
        "previous": previous,
        "summary": summary,
        "error": error,
        "details": details,
    }


def _process_host_alert(
    report: dict, previous_host: dict | None, now, cfg: Config
) -> tuple[dict | None, str, str | None]:
    """Return (event, alerted_status, last_alert_at) for the host reachability state."""
    previous_status = (previous_host or {}).get("alerted_status", "ok")
    previous_last = (previous_host or {}).get("last_alert_at")
    renotify = cfg.renotify_minutes * 60

    if not report.get("ok"):
        event = None
        if previous_status != "critical":
            event = _event(
                now=now,
                host=report,
                volume=None,
                event_type="alert",
                severity="critical",
                previous=previous_status,
                summary=report.get("error") or "host unreachable",
                error=report.get("error"),
            )
        elif _due(previous_last, now, renotify):
            event = _event(
                now=now,
                host=report,
                volume=None,
                event_type="reminder",
                severity="critical",
                previous=previous_status,
                summary=report.get("error") or "host still unreachable",
                error=report.get("error"),
            )
        last_alert = to_iso(now) if event else previous_last
        return event, "critical", last_alert

    if previous_status == "critical":
        event = _event(
            now=now,
            host=report,
            volume=None,
            event_type="recovery",
            severity="ok",
            previous="critical",
            summary="host is reachable again",
            error=(previous_host or {}).get("error"),
        )
        return event, "ok", None

    return None, "ok", None


def apply_reports(
    state: dict,
    reports: list[dict],
    cfg: Config,
    *,
    now=None,
    full_scan: bool = True,
) -> list[dict]:
    """Merge fresh reports into state and return alert/recovery events."""
    now = now or utcnow()
    renotify = cfg.renotify_minutes * 60
    previous_hosts = state.get("hosts") or {}
    new_hosts: dict[str, dict] = {}

    if not full_scan:
        for name, entry in previous_hosts.items():
            new_hosts[name] = copy.deepcopy(entry)

    events: list[dict] = []

    for report in reports:
        name = report["name"]
        previous_host = previous_hosts.get(name)
        host_event, alerted_status, last_alert_at = _process_host_alert(
            report, previous_host, now, cfg
        )
        if host_event:
            events.append(host_event)

        entry = copy.deepcopy(report)
        entry["alerted_status"] = alerted_status
        entry["last_alert_at"] = last_alert_at

        if not report.get("ok"):
            # Keep the last known volumes visible in the dashboard, but do not
            # treat them as missing or send duplicate volume alerts.
            old_volumes = (previous_host or {}).get("volumes") or {}
            preserved = copy.deepcopy(old_volumes)
            for volume in preserved.values():
                volume["stale"] = True
            entry["volumes"] = preserved
            new_hosts[name] = entry
            continue

        previous_volumes = (previous_host or {}).get("volumes") or {}
        current_volumes: dict[str, dict] = {}

        for key, volume in (report.get("volumes") or {}).items():
            volume = copy.deepcopy(volume)
            previous_volume = previous_volumes.get(key) or {}
            previous_alert_status = previous_volume.get("alerted_status", "ok")
            previous_last_alert = previous_volume.get("last_alert_at")
            status = volume.get("status", "ok")
            event = None

            if status in {"warning", "critical"}:
                if previous_alert_status != status:
                    event = _event(
                        now=now,
                        host=report,
                        volume=volume,
                        event_type="alert",
                        severity=status,
                        previous=previous_alert_status,
                        summary=(volume.get("reasons") or ["threshold exceeded"])[0],
                    )
                    previous_last_alert = to_iso(now)
                elif _due(previous_last_alert, now, renotify):
                    event = _event(
                        now=now,
                        host=report,
                        volume=volume,
                        event_type="reminder",
                        severity=status,
                        previous=previous_alert_status,
                        summary=(volume.get("reasons") or ["condition still active"])[0],
                    )
                    previous_last_alert = to_iso(now)
                volume["alerted_status"] = status
            elif status == "ok":
                if previous_alert_status in {"warning", "critical"}:
                    percent = volume.get("use_percent")
                    summary = (
                        f"usage back to {percent:.1f}%"
                        if percent is not None
                        else "condition cleared"
                    )
                    event = _event(
                        now=now,
                        host=report,
                        volume=volume,
                        event_type="recovery",
                        severity="ok",
                        previous=previous_alert_status,
                        summary=summary,
                    )
                volume["alerted_status"] = "ok"
                previous_last_alert = None
            else:
                # Unknown: keep previous alert bookkeeping so a temporary
                # collection gap does not look like a recovery.
                volume["alerted_status"] = previous_alert_status
                previous_last_alert = previous_volume.get("last_alert_at")

            volume["last_alert_at"] = previous_last_alert
            current_volumes[key] = volume
            if event:
                events.append(event)

        if cfg.alert_on_missing:
            for key, previous_volume in previous_volumes.items():
                if key in current_volumes:
                    continue
                previous_alert_status = previous_volume.get("alerted_status", "ok")
                previous_last_alert = previous_volume.get("last_alert_at")
                was_missing = bool(previous_volume.get("missing")) or previous_volume.get(
                    "status"
                ) == "missing"
                missing = copy.deepcopy(previous_volume)
                missing["status"] = "missing"
                missing["missing"] = True
                missing["stale"] = True
                missing["use_percent"] = None
                missing["reasons"] = ["volume no longer detected"]
                missing["alerted_status"] = "warning"
                missing["last_alert_at"] = previous_last_alert

                event = None
                if not was_missing:
                    event = _event(
                        now=now,
                        host=report,
                        volume=missing,
                        event_type="missing",
                        severity="warning",
                        previous=previous_alert_status,
                        summary="volume no longer detected",
                    )
                    missing["last_alert_at"] = to_iso(now)
                elif _due(previous_last_alert, now, renotify):
                    event = _event(
                        now=now,
                        host=report,
                        volume=missing,
                        event_type="reminder",
                        severity="warning",
                        previous="warning",
                        summary="volume is still not detected",
                    )
                    missing["last_alert_at"] = to_iso(now)
                current_volumes[key] = missing
                if event:
                    events.append(event)

        entry["volumes"] = current_volumes
        new_hosts[name] = entry

    state["hosts"] = new_hosts
    state["last_check"] = to_iso(now)
    state["generated_at"] = to_iso(now)
    return events
