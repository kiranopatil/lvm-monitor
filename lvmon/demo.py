"""Synthetic data so the dashboard can be explored without LVM present."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from .config import Config
from .evaluate import evaluate_volume
from .messages import snapshot_volume
from .util import to_iso, utcnow

GIB = 1024**3


def _demo_config() -> Config:
    return Config(
        path=None,
        base_dir=Path.cwd(),
        inventory=Path("hosts.txt"),
        state_file=Path("state.json"),
        log_file=Path("lvmon.log"),
        include_local=False,
    )


def _volume(
    key: str,
    kind: str,
    size_gib: float,
    percent: float | None,
    mountpoint: str | None,
    *,
    data_percent: float | None = None,
    metadata_percent: float | None = None,
    pool: str | None = None,
) -> dict:
    vg, lv = key.split("/", 1)
    total = int(size_gib * GIB)
    used = int(total * (percent or 0) / 100)
    avail = total - used if percent is not None else None
    dm_name = f"{vg.replace('-', '--')}-{lv.replace('-', '--')}"
    return {
        "key": key,
        "vg": vg,
        "lv": lv,
        "kind": kind,
        "device": f"/dev/mapper/{dm_name}",
        "size": total,
        "attr": "-wi-ao----",
        "active": True,
        "partial": False,
        "pool_lv": pool,
        "mountpoint": mountpoint,
        "fstype": "ext4" if mountpoint else None,
        "fs_total": total if percent is not None else None,
        "fs_used": used if percent is not None else None,
        "fs_avail": avail,
        "use_percent": percent,
        "data_percent": data_percent,
        "metadata_percent": metadata_percent,
        "monitored": percent is not None,
        "is_lvm": True,
        "status": "ok",
        "reasons": [],
        "note": None if mountpoint else "not mounted",
        "stale": False,
        "missing": False,
    }


def _host(name: str, target: str, volumes: list[dict], minutes_ago: int = 1) -> dict:
    cfg = _demo_config()
    volume_map = {}
    for volume in volumes:
        evaluate_volume(volume, cfg, name)
        volume_map[volume["key"]] = volume
    rank = {"ok": 0, "unknown": 0, "warning": 1, "critical": 2}
    status = max((volume["status"] for volume in volume_map.values()), key=lambda s: rank.get(s, 0))
    return {
        "name": name,
        "target": target,
        "is_local": target == "local",
        "ok": True,
        "error": None,
        "note": None,
        "lvm_available": True,
        "lvm_detected": True,
        "os": "Debian GNU/Linux 13 (trixie)",
        "checked_at": to_iso(utcnow() - dt.timedelta(minutes=minutes_ago)),
        "duration_ms": 240,
        "status": status,
        "counts": {
            "ok": sum(1 for v in volume_map.values() if v["status"] == "ok"),
            "warning": sum(1 for v in volume_map.values() if v["status"] == "warning"),
            "critical": sum(1 for v in volume_map.values() if v["status"] == "critical"),
            "unknown": 0,
        },
        "volumes": volume_map,
        "vgs": [
            {"vg_name": "vg0", "size": 640 * GIB, "free": 80 * GIB, "pv_count": 1, "lv_count": 3, "used_percent": 87.5},
            {"vg_name": "vg1", "size": 4096 * GIB, "free": 1200 * GIB, "pv_count": 2, "lv_count": 3, "used_percent": 70.7},
        ],
        "pvs": [
            {"pv_name": "/dev/sda2", "vg_name": "vg0", "size": 640 * GIB, "free": 80 * GIB},
            {"pv_name": "/dev/sdb1", "vg_name": "vg1", "size": 4096 * GIB, "free": 1200 * GIB},
        ],
        "alerted_status": status,
        "last_alert_at": to_iso(utcnow() - dt.timedelta(minutes=12)),
    }


def _history_event(host: dict, volume: dict, event_type: str, minutes_ago: int) -> dict:
    moment = utcnow() - dt.timedelta(minutes=minutes_ago)
    status = volume.get("status", "ok")
    severity = "ok" if event_type == "recovery" else status
    summary = "condition cleared" if event_type == "recovery" else (volume.get("reasons") or ["threshold exceeded"])[0]
    return {
        "time": to_iso(moment),
        "epoch": int(moment.timestamp()),
        "host": host["name"],
        "target": host["target"],
        "volume": volume["key"],
        "type": event_type,
        "severity": severity,
        "previous": "critical" if event_type == "recovery" else "ok",
        "summary": summary,
        "error": None,
        "details": snapshot_volume(volume),
        "delivery": {"email": "sent", "webhook": "sent"},
    }


def demo_state() -> dict:
    nas = _host(
        "nas",
        "admin@192.168.1.20",
        [
            _volume("vg0/root", "lv", 32, 41.6, "/"),
            _volume("vg0/data", "lv", 900, 76.8, "/srv/data"),
            _volume("vg1/media", "thin", 2048, 84.3, "/srv/media", pool="vg1/pool"),
            _volume(
                "vg1/pool",
                "thin-pool",
                3072,
                None,
                None,
                data_percent=47.5,
                metadata_percent=12.0,
            ),
        ],
        minutes_ago=1,
    )
    pi = _host(
        "pi",
        "admin@192.168.1.10",
        [
            _volume("vg0/root", "lv", 28, 93.5, "/"),
            _volume("vg0/docker", "thin", 120, 61.2, "/var/lib/docker", pool="vg0/thinpool"),
            _volume(
                "vg0/thinpool",
                "thin-pool",
                200,
                None,
                None,
                data_percent=88.1,
                metadata_percent=31.4,
            ),
        ],
        minutes_ago=2,
    )
    db = _host(
        "db",
        "admin@db.example.lan",
        [
            _volume("vg0/postgres", "lv", 500, 62.0, "/var/lib/postgresql"),
            _volume(
                "vg0/thinpool",
                "thin-pool",
                1024,
                None,
                None,
                data_percent=95.2,
                metadata_percent=44.8,
            ),
            _volume("vg0/archive", "thin", 1024, 71.4, "/srv/archive", pool="vg0/thinpool"),
            _volume(
                "vg0/snap-2026-12-01",
                "snapshot",
                500,
                None,
                None,
                data_percent=12.5,
            ),
        ],
        minutes_ago=3,
    )

    history = [
        _history_event(db, db["volumes"]["vg0/thinpool"], "alert", 38),
        _history_event(pi, pi["volumes"]["vg0/root"], "alert", 72),
        _history_event(nas, nas["volumes"]["vg1/media"], "alert", 130),
        _history_event(nas, nas["volumes"]["vg0/data"], "recovery", 190),
        _history_event(db, db["volumes"]["vg0/postgres"], "recovery", 260),
        _history_event(pi, pi["volumes"]["vg0/thinpool"], "alert", 410),
    ]
    history.sort(key=lambda event: event["epoch"], reverse=True)

    return {
        "version": 1,
        "demo": True,
        "generated_at": to_iso(utcnow()),
        "last_check": to_iso(utcnow()),
        "duration_seconds": 0.7,
        "hosts": {"nas": nas, "pi": pi, "db": db},
        "history": history,
    }
