"""Turn raw volume metrics into severity states."""

from __future__ import annotations

from .config import Config

RANK = {"ok": 0, "unknown": 0, "warning": 1, "critical": 2, "missing": 1}


def _worse(current: str, candidate: str) -> str:
    return candidate if RANK.get(candidate, 0) > RANK.get(current, 0) else current


def _threshold_status(percent: float, warning: float, critical: float) -> str:
    if percent >= critical:
        return "critical"
    if percent >= warning:
        return "warning"
    return "ok"


def evaluate_volume(volume: dict, cfg: Config, host_name: str) -> dict:
    """Attach status and human-readable reasons to one volume."""
    reasons: list[str] = []
    status = "ok"
    thresholds = cfg.thresholds_for(host_name, volume.get("vg", ""), volume.get("lv", ""))
    kind = volume.get("kind", "lv")

    if volume.get("partial"):
        status = _worse(status, "critical")
        reasons.append("logical volume is partial - a physical volume is missing")

    if not volume.get("active", True):
        reasons.append("logical volume is not active")

    percent = volume.get("use_percent")
    if percent is not None and kind != "thin-pool":
        state = _threshold_status(percent, thresholds.warning, thresholds.critical)
        if state != "ok":
            reasons.append(
                f"filesystem {percent:.1f}% used "
                f"(warning {thresholds.warning:g}%, critical {thresholds.critical:g}%)"
            )
        status = _worse(status, state)

    if kind == "thin-pool":
        data_percent = volume.get("data_percent")
        if data_percent is not None:
            state = _threshold_status(data_percent, cfg.thin_warning, cfg.thin_critical)
            if state != "ok":
                reasons.append(
                    f"thin pool data {data_percent:.1f}% used "
                    f"(warning {cfg.thin_warning:g}%, critical {cfg.thin_critical:g}%)"
                )
            status = _worse(status, state)
        metadata_percent = volume.get("metadata_percent")
        if metadata_percent is not None:
            state = _threshold_status(
                metadata_percent, cfg.thin_warning, cfg.thin_critical
            )
            if state != "ok":
                reasons.append(
                    f"thin pool metadata {metadata_percent:.1f}% used "
                    f"(warning {cfg.thin_warning:g}%, critical {cfg.thin_critical:g}%)"
                )
            status = _worse(status, state)

    if kind == "snapshot":
        cow_percent = volume.get("data_percent")
        if cow_percent is not None:
            state = _threshold_status(
                cow_percent, cfg.snapshot_warning, cfg.snapshot_critical
            )
            if state != "ok":
                reasons.append(
                    f"snapshot copy-on-write space {cow_percent:.1f}% used "
                    f"(warning {cfg.snapshot_warning:g}%, critical {cfg.snapshot_critical:g}%)"
                )
            status = _worse(status, state)

    volume["status"] = status
    volume["reasons"] = reasons
    volume["usage_checked"] = percent is not None or kind in {"thin-pool", "snapshot"}
    return volume


def evaluate_report(report: dict, cfg: Config) -> dict:
    if not report.get("ok"):
        report["status"] = "critical"
        report["counts"] = {"ok": 0, "warning": 0, "critical": 0, "unknown": 0}
        return report

    counts = {"ok": 0, "warning": 0, "critical": 0, "unknown": 0}
    worst = "ok"
    for volume in report.get("volumes", {}).values():
        evaluate_volume(volume, cfg, report["name"])
        status = volume.get("status", "ok")
        counts[status] = counts.get(status, 0) + 1
        worst = _worse(worst, status)
        if status == "unknown" and volume.get("monitored"):
            worst = _worse(worst, "unknown")

    report["status"] = worst
    report["counts"] = counts
    return report
