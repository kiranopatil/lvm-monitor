"""Human-readable alert text shared by the CLI and notification channels."""

from __future__ import annotations

from .util import fmt_bytes

SEVERITY_LABEL = {
    "ok": "OK",
    "warning": "WARNING",
    "critical": "CRITICAL",
    "unknown": "UNKNOWN",
    "missing": "MISSING",
}


def snapshot_volume(volume: dict) -> dict:
    return {
        "key": volume.get("key"),
        "kind": volume.get("kind"),
        "device": volume.get("device"),
        "mountpoint": volume.get("mountpoint"),
        "percent": volume.get("use_percent"),
        "data_percent": volume.get("data_percent"),
        "metadata_percent": volume.get("metadata_percent"),
        "fs_total": volume.get("fs_total"),
        "fs_used": volume.get("fs_used"),
        "fs_avail": volume.get("fs_avail"),
        "reasons": list(volume.get("reasons") or []),
        "note": volume.get("note"),
    }


def primary_percent(details: dict | None) -> float | None:
    if not details:
        return None
    for name in ("percent", "data_percent", "metadata_percent"):
        value = details.get(name)
        if value is not None:
            return float(value)
    return None


def format_event_title(event: dict) -> str:
    """Single-line label used in dashboards and log files."""
    severity = SEVERITY_LABEL.get(event.get("severity", "unknown"), "UNKNOWN")
    host = event.get("host", "?")
    volume = event.get("volume")
    if not volume:
        if event.get("type") == "recovery":
            return f"[OK] {host} reachable again"
        return f"[{severity}] {host} unreachable"
    if event.get("type") == "recovery":
        return f"[OK] {host} {volume} recovered"
    if event.get("type") == "missing":
        return f"[{severity}] {host} {volume} missing"
    percent = primary_percent(event.get("details"))
    suffix = f" {percent:.1f}%" if percent is not None else ""
    reminder = " still" if event.get("type") == "reminder" else ""
    return f"[{severity}] {host} {volume}{suffix}{reminder}"


def format_subject(event: dict) -> str:
    severity = SEVERITY_LABEL.get(event.get("severity", "unknown"), "UNKNOWN")
    host = event.get("host", "?")
    volume = event.get("volume")
    if not volume:
        if event.get("type") == "recovery":
            return f"[LVMON OK] {host} reachable again"
        return f"[LVMON {severity}] {host} unreachable"
    if event.get("type") == "recovery":
        return f"[LVMON OK] {host} {volume} recovered"
    if event.get("type") == "missing":
        return f"[LVMON {severity}] {host} {volume} no longer detected"
    percent = primary_percent(event.get("details"))
    suffix = f" {percent:.1f}%" if percent is not None else ""
    return f"[LVMON {severity}] {host} {volume}{suffix}"


def format_event_message(event: dict) -> str:
    """Multiline body used for email and push notifications."""
    host = event.get("host", "?")
    volume = event.get("volume")
    timestamp = event.get("time", "")
    previous = SEVERITY_LABEL.get(event.get("previous", "ok"), "OK")
    severity = event.get("severity", "warning")
    label = SEVERITY_LABEL.get(severity, "UNKNOWN")
    details = event.get("details") or {}
    event_type = event.get("type", "alert")

    lines: list[str] = []
    if not volume:
        lines.append(f"Host:      {host} ({event.get('target') or 'unknown target'})")
        if event_type == "recovery":
            lines.append("Status:    reachable again")
            lines.append(f"Previous error: {event.get('error') or previous}")
        else:
            lines.append(f"Status:    {label}")
            lines.append(f"Error:     {event.get('error') or 'host is unreachable'}")
    else:
        lines.append(f"Host:      {host}")
        lines.append(f"Volume:    {volume}")
        if details.get("kind"):
            lines.append(f"Type:      {details['kind']}")
        if details.get("device"):
            lines.append(f"Device:    {details['device']}")
        mountpoint = details.get("mountpoint")
        lines.append(f"Mounted:   {mountpoint or 'not mounted'}")

        if event_type == "recovery":
            lines.append(f"Status:    OK (was {previous})")
        elif event_type == "missing":
            lines.append("Status:    no longer detected")
        else:
            verb = "is still" if event_type == "reminder" else "is now"
            lines.append(f"Status:    {label} ({verb} {label.lower()}; was {previous})")

        percent = details.get("percent")
        if percent is not None:
            total = details.get("fs_total")
            used = details.get("fs_used")
            avail = details.get("fs_avail")
            lines.append(
                "Filesystem: "
                f"{percent:.1f}% used - {fmt_bytes(used)} of {fmt_bytes(total)}, "
                f"{fmt_bytes(avail)} free"
            )
        if details.get("data_percent") is not None:
            lines.append(f"Pool data:      {details['data_percent']:.1f}% used")
        if details.get("metadata_percent") is not None:
            lines.append(f"Pool metadata:  {details['metadata_percent']:.1f}% used")

        reasons = details.get("reasons") or []
        if reasons:
            lines.append("Reasons:")
            lines.extend(f"  - {reason}" for reason in reasons)

    lines.append(f"Time:      {timestamp}")
    if event.get("type") == "reminder":
        lines.append("This is a repeat reminder; the condition is still active.")
    return "\n".join(lines)


def format_event_summary(event: dict) -> str:
    """One line suitable for logs and terminal output."""
    return f"{format_event_title(event)} - {event.get('summary', '')}".strip(" -")
