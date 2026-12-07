"""Collect LVM topology and filesystem usage from local or remote hosts."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time

from .config import Config, Host
from .util import parse_bytes, parse_float, to_iso, utcnow

SECTION_MARK = "@@SECTION:"
RC_MARK = "@@RC:"

PSEUDO_FS = {
    "tmpfs",
    "devtmpfs",
    "devpts",
    "proc",
    "sysfs",
    "cgroup",
    "cgroup2",
    "securityfs",
    "debugfs",
    "tracefs",
    "pstore",
    "bpf",
    "configfs",
    "fusectl",
    "mqueue",
    "hugetlbfs",
    "squashfs",
    "overlay",
    "ramfs",
    "autofs",
    "efivarfs",
    "rpc_pipefs",
    "nfsd",
    "binfmt_misc",
    "nsfs",
    "fuse.gvfsd-fuse",
    "fuse.portal",
}

LVS_FIELDS = (
    "lv_name,vg_name,lv_size,lv_attr,lv_path,lv_dm_path,pool_lv,"
    "data_percent,metadata_percent"
)
LVS_BASIC_FIELDS = "lv_name,vg_name,lv_size,lv_attr,lv_path"
VGS_FIELDS = "vg_name,vg_size,vg_free,pv_count,lv_count"
PVS_FIELDS = "pv_name,vg_name,pv_size,pv_free"

LVS_TEXT_FIELDS = [
    "lv_name",
    "vg_name",
    "lv_size",
    "lv_attr",
    "lv_path",
    "pool_lv",
    "data_percent",
    "metadata_percent",
]
VGS_TEXT_FIELDS = ["vg_name", "vg_size", "vg_free", "pv_count", "lv_count"]
PVS_TEXT_FIELDS = ["pv_name", "vg_name", "pv_size", "pv_free"]


def _commands(sudo: bool) -> list[tuple[str, str]]:
    prefix = "sudo -n " if sudo else ""
    return [
        (
            "lvs",
            f"{prefix}lvs --units b --nosuffix --reportformat json -o {LVS_FIELDS}",
        ),
        (
            "lvs_basic",
            f"{prefix}lvs --units b --nosuffix --reportformat json -o {LVS_BASIC_FIELDS}",
        ),
        (
            "vgs",
            f"{prefix}vgs --units b --nosuffix --reportformat json -o {VGS_FIELDS}",
        ),
        (
            "pvs",
            f"{prefix}pvs --units b --nosuffix --reportformat json -o {PVS_FIELDS}",
        ),
        (
            "lvs_text",
            f"{prefix}lvs --noheadings --separator '|' --units b --nosuffix "
            f"-o {','.join(LVS_TEXT_FIELDS)}",
        ),
        (
            "vgs_text",
            f"{prefix}vgs --noheadings --separator '|' --units b --nosuffix "
            f"-o {','.join(VGS_TEXT_FIELDS)}",
        ),
        (
            "pvs_text",
            f"{prefix}pvs --noheadings --separator '|' --units b --nosuffix "
            f"-o {','.join(PVS_TEXT_FIELDS)}",
        ),
        ("findmnt", "findmnt --json --list -o TARGET,SOURCE,FSTYPE"),
        ("lsblk", "lsblk --json --list -o NAME,KNAME,TYPE,MOUNTPOINT,FSTYPE"),
        ("df", "df -P -B1"),
        ("osrelease", "cat /etc/os-release"),
    ]


def build_script(sudo: bool = False) -> str:
    """Build one POSIX shell script that gathers everything in a single round trip."""
    lines = ["set +e", "export LC_ALL=C"]
    for name, command in _commands(sudo):
        lines.append(f"printf '@@SECTION:{name}@@\\n'")
        lines.append(f"{command} 2>&1")
        lines.append("printf '\\n@@RC:%s@@\\n' \"$?\"")
    return "\n".join(lines) + "\n"


def parse_sections(text: str) -> dict[str, dict]:
    """Split collector output into {section: {"rc": int, "output": str}}."""
    sections: dict[str, dict] = {}
    current: str | None = None
    buffer: list[str] = []
    rc: int | None = None

    def flush() -> None:
        if current is not None:
            sections[current] = {
                "rc": rc if rc is not None else 0,
                "output": "\n".join(buffer).strip("\n"),
            }

    for line in text.splitlines():
        if line.startswith(SECTION_MARK) and line.endswith("@@"):
            flush()
            current = line[len(SECTION_MARK) : -2]
            buffer = []
            rc = None
        elif line.startswith(RC_MARK) and line.endswith("@@"):
            try:
                rc = int(line[len(RC_MARK) : -2])
            except ValueError:
                rc = 1
        elif current is not None:
            buffer.append(line)
    flush()
    return sections


def extract_json(text: str):
    """Pull a JSON object out of command output that may also contain warnings."""
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None


def _json_rows(data, kind: str) -> list[dict]:
    if not isinstance(data, dict):
        return []
    report = data.get("report")
    if not isinstance(report, list) or not report:
        return []
    # The JSON report nests entries under the singular object name ("lv",
    # "vg", "pv") even though the command is called "lvs"/"vgs"/"pvs".
    object_name = {"lvs": "lv", "vgs": "vg", "pvs": "pv"}.get(kind, kind)
    rows = report[0].get(object_name) if isinstance(report[0], dict) else None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def parse_text_rows(text: str, fields: list[str]) -> list[dict]:
    rows = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or "|" not in stripped:
            continue
        parts = [part.strip() for part in stripped.split("|")]
        if len(parts) < len(fields):
            continue
        if parts[0].startswith("Unknown") or "not found" in parts[0].lower():
            continue
        rows.append(dict(zip(fields, parts)))
    return rows


def _normalise_lv_row(row: dict) -> dict:
    return {
        "lv_name": str(row.get("lv_name", "")).strip(),
        "vg_name": str(row.get("vg_name", "")).strip(),
        "lv_size": parse_bytes(row.get("lv_size")),
        "lv_attr": str(row.get("lv_attr", "")).strip(),
        "lv_path": str(row.get("lv_path", "")).strip(),
        "lv_dm_path": str(row.get("lv_dm_path", "")).strip(),
        "pool_lv": str(row.get("pool_lv", "")).strip(),
        "data_percent": parse_float(row.get("data_percent")),
        "metadata_percent": parse_float(row.get("metadata_percent")),
    }


def _normalise_vg_row(row: dict) -> dict:
    size = parse_bytes(row.get("vg_size"))
    free = parse_bytes(row.get("vg_free"))
    used_percent = None
    if size:
        used_percent = max(0.0, min(100.0, (size - (free or 0)) / size * 100.0))
    return {
        "vg_name": str(row.get("vg_name", "")).strip(),
        "size": size,
        "free": free,
        "pv_count": _as_int(row.get("pv_count")),
        "lv_count": _as_int(row.get("lv_count")),
        "used_percent": used_percent,
    }


def _normalise_pv_row(row: dict) -> dict:
    return {
        "pv_name": str(row.get("pv_name", "")).strip(),
        "vg_name": str(row.get("vg_name", "")).strip(),
        "size": parse_bytes(row.get("pv_size")),
        "free": parse_bytes(row.get("pv_free")),
    }


def _as_int(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _read_lvm_rows(sections: dict, kind: str, text_kind: str, text_fields: list[str]):
    """Return (rows, available, error) using JSON first, then separator fallback."""
    primary = sections.get(kind) or {}
    basic = sections.get("lvs_basic" if kind == "lvs" else f"{kind}_basic") or {}
    text_section = sections.get(text_kind) or {}

    attempts = [primary]
    if kind == "lvs":
        attempts.append(basic)

    json_seen = False
    for section in attempts:
        output = str(section.get("output", ""))
        if not output:
            continue
        data = extract_json(output)
        if data is None:
            continue
        json_seen = True
        rows = _json_rows(data, kind)
        if rows:
            normaliser = {
                "lvs": _normalise_lv_row,
                "vgs": _normalise_vg_row,
                "pvs": _normalise_pv_row,
            }[kind]
            return [normaliser(row) for row in rows], True, None
        if section.get("rc", 0) in (0, 5):
            return [], True, None

    text_rows = parse_text_rows(str(text_section.get("output", "")), text_fields)
    if text_rows:
        normaliser = {
            "lvs": _normalise_lv_row,
            "vgs": _normalise_vg_row,
            "pvs": _normalise_pv_row,
        }[kind]
        return [normaliser(row) for row in text_rows], True, None

    combined = " ".join(str(attempt.get("output", "")) for attempt in attempts).lower()
    if "not found" in combined or "command not found" in combined:
        return [], False, None
    if json_seen:
        return [], True, None
    if "no volume groups found" in combined or "no volume group found" in combined:
        return [], True, None
    if kind == "lvs":
        rc = primary.get("rc", 1)
        if rc == 0 and not str(primary.get("output", "")).strip():
            return [], True, None
        output = str(primary.get("output", "")) or str(basic.get("output", ""))
        if "permission denied" in combined:
            return [], False, "permission denied running lvs (use sudo in the inventory)"
        return [], False, output.strip()[:400] or f"lvs exited with status {rc}"
    return [], True, None


def parse_df(text: str) -> dict[str, dict]:
    """Parse `df -P -B1` into {mountpoint: usage}."""
    entries: dict[str, dict] = {}
    for line in text.splitlines()[1:]:
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        source, size, used, available, percent, mountpoint = parts
        if not size.isdigit() or not used.isdigit() or not available.isdigit():
            continue
        total = int(size)
        used_bytes = int(used)
        avail_bytes = int(available)
        entries[mountpoint] = {
            "source": source,
            "total": total,
            "used": used_bytes,
            "avail": avail_bytes,
            "percent": parse_float(percent),
        }
    return entries


def parse_findmnt(text: str) -> list[dict]:
    data = extract_json(text)
    if not isinstance(data, dict):
        return []
    filesystems = data.get("filesystems")
    if not isinstance(filesystems, list):
        return []
    entries = []
    for item in filesystems:
        if not isinstance(item, dict):
            continue
        target = str(item.get("target", "")).strip()
        source = str(item.get("source", "")).strip()
        fstype = str(item.get("fstype", "")).strip()
        if target:
            entries.append({"target": target, "source": source, "fstype": fstype})
    return entries


def _dm_path(vg: str, lv: str) -> str:
    return f"/dev/mapper/{vg.replace('-', '--')}-{lv.replace('-', '--')}"


def parse_lsblk(text: str) -> list[dict]:
    """Parse lsblk JSON into a flat list (including nested children)."""
    data = extract_json(text)
    if not isinstance(data, dict):
        return []
    entries: list[dict] = []

    def walk(devices) -> None:
        if not isinstance(devices, list):
            return
        for device in devices:
            if not isinstance(device, dict):
                continue
            entries.append(
                {
                    "name": str(device.get("name", "")).strip(),
                    "kname": str(device.get("kname", "")).strip(),
                    "type": str(device.get("type", "")).strip(),
                    "mountpoint": str(device.get("mountpoint", "") or "").strip(),
                    "fstype": str(device.get("fstype", "") or "").strip(),
                }
            )
            walk(device.get("children"))

    walk(data.get("blockdevices"))
    return entries


def _candidate_devices(row: dict) -> set[str]:
    vg = row["vg_name"]
    lv = row["lv_name"]
    candidates = {
        row.get("lv_path", ""),
        row.get("lv_dm_path", ""),
        _dm_path(vg, lv) if vg else "",
        f"/dev/{vg}/{lv}" if vg else "",
    }
    return {candidate for candidate in candidates if candidate}


def _usage_percent(total: int | None, used: int | None, avail: int | None) -> float | None:
    if used is None:
        return None
    if avail is not None and (used + avail) > 0:
        return round(used / (used + avail) * 100.0, 2)
    if total:
        return round(used / total * 100.0, 2)
    return None


def _kind_for(row: dict) -> str:
    attr = row["lv_attr"]
    first = attr[:1]
    if row["pool_lv"]:
        return "thin"
    if first in {"t", "T"}:
        return "thin-pool"
    if first in {"s", "S"}:
        return "snapshot"
    if first in {"m", "M", "i", "I", "l", "L"}:
        return "mirror"
    if first in {"r", "R"}:
        return "raid"
    if first in {"v", "V"}:
        return "virtual"
    if first == "c":
        return "crypt"
    return "lv"


def _os_pretty_name(sections: dict) -> str | None:
    output = str((sections.get("osrelease") or {}).get("output", ""))
    for line in output.splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def parse_host_output(
    host: Host,
    sections: dict,
    cfg: Config,
    *,
    duration_ms: int | None = None,
) -> dict:
    """Convert raw collector sections into a host report."""
    checked_at = to_iso(utcnow())
    lv_rows, lvm_available, lvs_error = _read_lvm_rows(
        sections, "lvs", "lvs_text", LVS_TEXT_FIELDS
    )
    vg_rows, _, _ = _read_lvm_rows(sections, "vgs", "vgs_text", VGS_TEXT_FIELDS)
    pv_rows, _, _ = _read_lvm_rows(sections, "pvs", "pvs_text", PVS_TEXT_FIELDS)

    findmnt_entries = parse_findmnt(str((sections.get("findmnt") or {}).get("output", "")))
    lsblk_entries = parse_lsblk(str((sections.get("lsblk") or {}).get("output", "")))
    df_entries = parse_df(str((sections.get("df") or {}).get("output", "")))

    findmnt_by_source: dict[str, dict] = {}
    for entry in sorted(findmnt_entries, key=lambda e: len(e["target"])):
        findmnt_by_source.setdefault(entry["source"], entry)

    lsblk_by_name: dict[str, dict] = {}
    lsblk_by_device: dict[str, dict] = {}
    for entry in lsblk_entries:
        if entry["name"]:
            lsblk_by_name.setdefault(entry["name"], entry)
        if entry["kname"]:
            lsblk_by_device.setdefault(f"/dev/{entry['kname']}", entry)

    df_by_mount = df_entries
    df_by_source: dict[str, dict] = {}
    for mountpoint, usage in sorted(df_entries.items(), key=lambda item: len(item[0])):
        df_by_source.setdefault(usage["source"], {**usage, "target": mountpoint})

    claimed_mounts: set[str] = set()
    volumes: dict[str, dict] = {}
    seen_lvs: set[str] = set()

    for row in lv_rows:
        vg = row["vg_name"]
        lv = row["lv_name"]
        if not lv:
            continue
        key = f"{vg}/{lv}" if vg else lv
        if key in seen_lvs:
            continue
        seen_lvs.add(key)

        candidates = _candidate_devices(row)
        # Some systems report the kname (/dev/dm-0) rather than the mapper
        # symlink. lsblk lets us connect the two.
        for candidate in list(candidates):
            base = candidate.rsplit("/", 1)[-1]
            device = lsblk_by_name.get(base)
            if device and device["kname"]:
                candidates.add(f"/dev/{device['kname']}")

        mount = None
        for candidate in candidates:
            if candidate in findmnt_by_source:
                mount = findmnt_by_source[candidate]
                break
        if mount is None:
            for candidate in candidates:
                if candidate in df_by_source:
                    mount = df_by_source[candidate]
                    break
        if mount is None:
            for candidate in candidates:
                device = lsblk_by_device.get(candidate)
                if device and device["mountpoint"]:
                    mount = {
                        "target": device["mountpoint"],
                        "source": candidate,
                        "fstype": device["fstype"],
                    }
                    break

        mountpoint = mount["target"] if mount else None
        fstype = mount.get("fstype") if mount else None
        usage = df_by_mount.get(mountpoint) if mountpoint else None
        if usage is None and mount and mount.get("source") in df_by_source:
            usage = df_by_source[mount["source"]]

        fs_total = fs_used = fs_avail = None
        use_percent = None
        if usage:
            fs_total = usage["total"]
            fs_used = usage["used"]
            fs_avail = usage["avail"]
            use_percent = _usage_percent(fs_total, fs_used, fs_avail)
            claimed_mounts.add(mountpoint or "")

        note = None
        if not mountpoint:
            note = "not mounted"
        elif usage is None:
            note = "no usage data"

        attr = row["lv_attr"]
        active = len(attr) <= 4 or attr[4] == "a"
        partial = len(attr) >= 10 and attr[9] == "p"

        volumes[key] = {
            "key": key,
            "vg": vg,
            "lv": lv,
            "kind": _kind_for(row),
            "device": row.get("lv_dm_path") or row.get("lv_path") or (
                _dm_path(vg, lv) if vg else ""
            ),
            "size": row["lv_size"],
            "attr": attr,
            "active": active,
            "partial": partial,
            "pool_lv": row["pool_lv"] or None,
            "mountpoint": mountpoint,
            "fstype": fstype,
            "fs_total": fs_total,
            "fs_used": fs_used,
            "fs_avail": fs_avail,
            "use_percent": use_percent,
            "data_percent": row["data_percent"],
            "metadata_percent": row["metadata_percent"],
            "monitored": use_percent is not None,
            "is_lvm": True,
            "status": "ok",
            "reasons": [],
            "note": note,
            "stale": False,
            "missing": False,
        }

    if cfg.include_non_lvm:
        seen_sources: set[str] = set()
        for entry in sorted(findmnt_entries, key=lambda e: len(e["target"])):
            source = entry["source"]
            target = entry["target"]
            fstype = entry["fstype"]
            if not source.startswith("/dev/"):
                continue
            if fstype in PSEUDO_FS:
                continue
            if target in claimed_mounts or source in seen_sources:
                continue
            usage = df_by_mount.get(target)
            if usage is None:
                continue
            seen_sources.add(source)
            use_percent = _usage_percent(usage["total"], usage["used"], usage["avail"])
            key = f"fs:{target}"
            volumes[key] = {
                "key": key,
                "vg": "",
                "lv": target,
                "kind": "filesystem",
                "device": source,
                "size": usage["total"],
                "attr": "",
                "active": True,
                "partial": False,
                "pool_lv": None,
                "mountpoint": target,
                "fstype": fstype,
                "fs_total": usage["total"],
                "fs_used": usage["used"],
                "fs_avail": usage["avail"],
                "use_percent": use_percent,
                "data_percent": None,
                "metadata_percent": None,
                "monitored": True,
                "is_lvm": False,
                "status": "ok",
                "reasons": [],
                "note": None,
                "stale": False,
                "missing": False,
            }

    lvm_detected = bool(lv_rows)
    note = None
    if not lvm_available and lvs_error is None:
        note = "LVM tools not installed"
    elif lvm_available and not lvm_detected:
        note = "LVM available, no volumes found"
    if host.is_local:
        note = f"{note}; local host" if note else "local host"

    ok = lvs_error is None or (lvm_available and lvm_detected)
    error = None
    if lvs_error:
        ok = False
        error = lvs_error

    return {
        "name": host.name,
        "target": host.target,
        "is_local": host.is_local,
        "ok": ok,
        "error": error,
        "note": note,
        "lvm_available": lvm_available,
        "lvm_detected": lvm_detected,
        "os": _os_pretty_name(sections),
        "checked_at": checked_at,
        "duration_ms": duration_ms,
        "status": "ok",
        "volumes": volumes,
        "vgs": vg_rows,
        "pvs": pv_rows,
    }


def _ssh_argv(host: Host, cfg: Config) -> list[str]:
    argv = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={cfg.connect_timeout}",
        "-o",
        "StrictHostKeyChecking=accept-new",
    ]
    if cfg.ssh_multiplex:
        control_dir = os.path.join(tempfile.gettempdir(), f"lvmon-ssh-{os.getuid()}")
        os.makedirs(control_dir, mode=0o700, exist_ok=True)
        argv.extend(
            [
                "-o",
                "ControlMaster=auto",
                "-o",
                f"ControlPath={control_dir}/%C",
                "-o",
                f"ControlPersist={cfg.ssh_control_persist}s",
            ]
        )
    argv.extend(cfg.ssh_extra_options)
    target = host.target
    match = re.fullmatch(r"([^:\[\]]+):(\d+)", target)
    if match:
        target, port = match.groups()
        argv.extend(["-p", port])
    argv.extend([target, "sh", "-s"])
    return argv


def collect_host(host: Host, cfg: Config) -> dict:
    started = time.monotonic()

    def failed(message: str) -> dict:
        return {
            "name": host.name,
            "target": host.target,
            "is_local": host.is_local,
            "ok": False,
            "error": message,
            "note": None,
            "lvm_available": False,
            "lvm_detected": False,
            "os": None,
            "checked_at": to_iso(utcnow()),
            "duration_ms": int((time.monotonic() - started) * 1000),
            "status": "critical",
            "volumes": {},
            "vgs": [],
            "pvs": [],
        }

    if host.is_local:
        argv = ["sh", "-s"]
    else:
        argv = _ssh_argv(host, cfg)

    timeout = cfg.command_timeout + (0 if host.is_local else cfg.connect_timeout + 5)
    try:
        process = subprocess.run(
            argv,
            input=build_script(host.sudo),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return failed(f"collector timed out after {timeout}s")
    except FileNotFoundError:
        client = "sh" if host.is_local else "ssh"
        return failed(f"{client} client not found on this machine")
    except Exception as exc:  # pragma: no cover - defensive
        return failed(f"collector failed: {exc}")

    sections = parse_sections(process.stdout)
    if not sections:
        detail = (process.stderr or process.stdout or "").strip()
        return failed(detail[:400] or f"collector exited with status {process.returncode}")

    if not host.is_local and process.returncode == 255:
        detail = (process.stderr or process.stdout or "").strip()
        return failed(detail[:400] or "ssh connection failed")

    report = parse_host_output(
        host,
        sections,
        cfg,
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    if not host.is_local and not report["lvm_available"] and not report["error"]:
        # Reachable, but neither lvs nor osrelease produced anything useful.
        os_section = sections.get("osrelease") or {}
        if os_section.get("rc", 1) != 0 and not report["volumes"]:
            report["ok"] = False
            report["error"] = "remote shell produced no usable output"
    return report


def collect_all(cfg: Config, names: list[str] | None = None) -> list[dict]:
    from concurrent.futures import ThreadPoolExecutor

    selected = cfg.hosts
    if names:
        wanted = {name.strip() for name in names if name.strip()}
        known = {host.name for host in cfg.hosts}
        missing = wanted - known
        if missing:
            raise ValueError(f"unknown host(s): {', '.join(sorted(missing))}")
        selected = [host for host in cfg.hosts if host.name in wanted]

    if not selected:
        return []

    workers = min(cfg.parallel, len(selected))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda host: collect_host(host, cfg), selected))
