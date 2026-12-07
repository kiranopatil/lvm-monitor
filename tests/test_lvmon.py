"""Unit tests for LVM Watch. Run with: python3 -m unittest discover -s tests -v"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lvmon.collect import (
    _dm_path,
    build_script,
    parse_df,
    parse_findmnt,
    parse_host_output,
    parse_sections,
)
from lvmon.config import Config, ConfigError, Host, load_config, load_inventory
from lvmon.demo import demo_state
from lvmon.evaluate import evaluate_volume
from lvmon.messages import format_event_message, format_event_title, format_subject
from lvmon.notify import _webhook_payload
from lvmon.state import apply_reports
from lvmon.util import parse_bytes, parse_iso


def make_config(**overrides) -> Config:
    base = tempfile.mkdtemp(prefix="lvmon-test-")
    values = dict(
        path=None,
        base_dir=Path(base),
        inventory=Path(base) / "hosts.txt",
        state_file=Path(base) / "state.json",
        log_file=Path(base) / "lvmon.log",
        include_local=False,
    )
    values.update(overrides)
    return Config(**values)


def fixture_sections() -> dict:
    lvs = {
        "report": [
            {
                "lv": [
                    {
                        "lv_name": "root",
                        "vg_name": "vg0",
                        "lv_size": "10737418240",
                        "lv_attr": "-wi-ao----",
                        "lv_path": "/dev/vg0/root",
                        "lv_dm_path": "/dev/mapper/vg0-root",
                        "pool_lv": "",
                        "data_percent": "",
                        "metadata_percent": "",
                    },
                    {
                        "lv_name": "data",
                        "vg_name": "vg0",
                        "lv_size": "107374182400",
                        "lv_attr": "-wi-ao----",
                        "lv_path": "/dev/vg0/data",
                        "lv_dm_path": "/dev/mapper/vg0-data",
                        "pool_lv": "",
                        "data_percent": "",
                        "metadata_percent": "",
                    },
                    {
                        "lv_name": "pool",
                        "vg_name": "vg1",
                        "lv_size": "53687091200",
                        "lv_attr": "twi-aotz--",
                        "lv_path": "/dev/vg1/pool",
                        "lv_dm_path": "/dev/mapper/vg1-pool",
                        "pool_lv": "",
                        "data_percent": "85.00",
                        "metadata_percent": "20.00",
                    },
                    {
                        "lv_name": "snap",
                        "vg_name": "vg0",
                        "lv_size": "21474836480",
                        "lv_attr": "swi-a-s---",
                        "lv_path": "/dev/vg0/snap",
                        "lv_dm_path": "/dev/mapper/vg0-snap",
                        "pool_lv": "",
                        "data_percent": "82.00",
                        "metadata_percent": "",
                    },
                ]
            }
        ]
    }
    vgs = {
        "report": [
            {
                "vg": [
                    {
                        "vg_name": "vg0",
                        "vg_size": "120000000000",
                        "vg_free": "10000000000",
                        "pv_count": "1",
                        "lv_count": "3",
                    }
                ]
            }
        ]
    }
    pvs = {
        "report": [
            {
                "pv": [
                    {
                        "pv_name": "/dev/sda2",
                        "vg_name": "vg0",
                        "pv_size": "120000000000",
                        "pv_free": "10000000000",
                    }
                ]
            }
        ]
    }
    findmnt = {
        "filesystems": [
            {"target": "/", "source": "/dev/mapper/vg0-root", "fstype": "ext4"},
            {"target": "/srv/data", "source": "/dev/mapper/vg0-data", "fstype": "xfs"},
            {"target": "/boot", "source": "/dev/sda1", "fstype": "ext4"},
        ]
    }
    df = (
        "Filesystem 1-blocks Used Available Capacity Mounted on\n"
        "/dev/mapper/vg0-root 10000000000 4000000000 6000000000 40% /\n"
        "/dev/mapper/vg0-data 100000000000 91000000000 9000000000 91% /srv/data\n"
        "/dev/sda1 500000000 100000000 400000000 20% /boot\n"
    )
    return {
        "lvs": {"rc": 0, "output": json.dumps(lvs)},
        "vgs": {"rc": 0, "output": json.dumps(vgs)},
        "pvs": {"rc": 0, "output": json.dumps(pvs)},
        "findmnt": {"rc": 0, "output": json.dumps(findmnt)},
        "df": {"rc": 0, "output": df},
        "osrelease": {"rc": 0, "output": 'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"'},
    }


class ParseTests(unittest.TestCase):
    def test_parse_bytes(self):
        self.assertEqual(parse_bytes("10737418240"), 10737418240)
        self.assertEqual(parse_bytes("1.5g"), int(1.5 * 1024**3))
        self.assertEqual(parse_bytes("512"), 512)
        self.assertIsNone(parse_bytes(""))
        self.assertIsNone(parse_bytes("garbage"))

    def test_parse_sections(self):
        script_output = (
            "@@SECTION:lvs@@\n"
            '{"report": [{"lv": []}]}\n'
            "@@RC:0@@\n"
            "@@SECTION:df@@\n"
            "Filesystem 1-blocks Used Available Capacity Mounted on\n"
            "@@RC:0@@\n"
        )
        sections = parse_sections(script_output)
        self.assertEqual(set(sections), {"lvs", "df"})
        self.assertEqual(sections["lvs"]["rc"], 0)
        self.assertIn('"lv": []', sections["lvs"]["output"])

    def test_build_script_has_sections(self):
        script = build_script(sudo=True)
        self.assertIn("@@SECTION:lvs@@", script)
        self.assertIn("sudo -n lvs", script)
        self.assertIn("@@SECTION:findmnt@@", script)

    def test_parse_df(self):
        entries = parse_df(
            "Filesystem 1-blocks Used Available Capacity Mounted on\n"
            "/dev/mapper/vg0-root 1000 400 600 40% /\n"
            "tmpfs 100 0 100 0% /run\n"
        )
        self.assertEqual(entries["/"]["total"], 1000)
        self.assertEqual(entries["/"]["used"], 400)
        self.assertEqual(entries["/"]["avail"], 600)

    def test_parse_findmnt(self):
        entries = parse_findmnt(
            json.dumps(
                {"filesystems": [{"target": "/", "source": "/dev/mapper/vg0-root", "fstype": "ext4"}]}
            )
        )
        self.assertEqual(entries[0]["target"], "/")
        self.assertEqual(entries[0]["source"], "/dev/mapper/vg0-root")

    def test_collect_maps_mounts_and_usage(self):
        cfg = make_config()
        report = parse_host_output(Host("nas", "admin@nas"), fixture_sections(), cfg)
        self.assertTrue(report["ok"])
        self.assertTrue(report["lvm_available"])
        self.assertTrue(report["lvm_detected"])
        self.assertEqual(report["os"], "Debian GNU/Linux 13 (trixie)")

        volumes = report["volumes"]
        self.assertEqual(volumes["vg0/root"]["mountpoint"], "/")
        self.assertAlmostEqual(volumes["vg0/root"]["use_percent"], 40.0)
        self.assertEqual(volumes["vg0/data"]["mountpoint"], "/srv/data")
        self.assertEqual(volumes["vg1/pool"]["kind"], "thin-pool")
        self.assertEqual(volumes["vg0/snap"]["kind"], "snapshot")
        self.assertAlmostEqual(volumes["vg1/pool"]["data_percent"], 85.0)

    def test_collect_uses_text_fallback(self):
        cfg = make_config()
        sections = fixture_sections()
        sections["lvs"] = {
            "rc": 5,
            "output": "  Unknown field 'lv_dm_path' in report\n",
        }
        sections["lvs_basic"] = {"rc": 5, "output": "  Unknown field 'lv_dm_path' in report\n"}
        sections["lvs_text"] = {
            "rc": 0,
            "output": "root|vg0|10737418240|-wi-ao----|/dev/vg0/root|||\n",
        }
        report = parse_host_output(Host("nas", "admin@nas"), sections, cfg)
        self.assertTrue(report["ok"])
        self.assertIn("vg0/root", report["volumes"])

    def test_collect_without_lvm_tools(self):
        cfg = make_config()
        sections = fixture_sections()
        sections["lvs"] = {"rc": 127, "output": "sh: 1: lvs: not found"}
        sections["vgs"] = {"rc": 127, "output": "sh: 1: vgs: not found"}
        sections["pvs"] = {"rc": 127, "output": "sh: 1: pvs: not found"}
        sections["lvs_text"] = {"rc": 127, "output": "sh: 1: lvs: not found"}
        report = parse_host_output(Host("nas", "admin@nas"), sections, cfg)
        self.assertTrue(report["ok"])
        self.assertFalse(report["lvm_available"])
        self.assertFalse(report["lvm_detected"])
        self.assertIn("not installed", report["note"])

    def test_dm_path_escaping(self):
        self.assertEqual(_dm_path("my-vg", "data-lv"), "/dev/mapper/my--vg-data--lv")

    def test_dm_path_escaping_matches_findmnt(self):
        cfg = make_config()
        sections = fixture_sections()
        sections["lvs"]["output"] = json.dumps(
            {
                "report": [
                    {
                        "lv": [
                            {
                                "lv_name": "data-lv",
                                "vg_name": "my-vg",
                                "lv_size": "1000",
                                "lv_attr": "-wi-ao----",
                                "lv_path": "",
                                "lv_dm_path": "",
                                "pool_lv": "",
                                "data_percent": "",
                                "metadata_percent": "",
                            }
                        ]
                    }
                ]
            }
        )
        sections["findmnt"]["output"] = json.dumps(
            {
                "filesystems": [
                    {
                        "target": "/srv",
                        "source": "/dev/mapper/my--vg-data--lv",
                        "fstype": "ext4",
                    }
                ]
            }
        )
        sections["df"]["output"] = (
            "Filesystem 1-blocks Used Available Capacity Mounted on\n"
            "/dev/mapper/my--vg-data--lv 1000 250 750 25% /srv\n"
        )
        report = parse_host_output(Host("nas", "admin@nas"), sections, cfg)
        self.assertEqual(report["volumes"]["my-vg/data-lv"]["mountpoint"], "/srv")

    def test_dm_kernel_name_fallback(self):
        cfg = make_config()
        sections = fixture_sections()
        sections["lvs"]["output"] = json.dumps(
            {
                "report": [
                    {
                        "lv": [
                            {
                                "lv_name": "data",
                                "vg_name": "vg0",
                                "lv_size": "1000",
                                "lv_attr": "-wi-ao----",
                                "lv_path": "/dev/vg0/data",
                                "lv_dm_path": "/dev/mapper/vg0-data",
                                "pool_lv": "",
                                "data_percent": "",
                                "metadata_percent": "",
                            }
                        ]
                    }
                ]
            }
        )
        sections["findmnt"]["output"] = json.dumps(
            {"filesystems": [{"target": "/srv/data", "source": "/dev/dm-0", "fstype": "ext4"}]}
        )
        sections["lsblk"] = {
            "rc": 0,
            "output": json.dumps(
                {
                    "blockdevices": [
                        {
                            "name": "vg0-data",
                            "kname": "dm-0",
                            "type": "lvm",
                            "mountpoint": "/srv/data",
                            "fstype": "ext4",
                        }
                    ]
                }
            ),
        }
        sections["df"]["output"] = (
            "Filesystem 1-blocks Used Available Capacity Mounted on\n"
            "/dev/dm-0 1000 250 750 25% /srv/data\n"
        )
        report = parse_host_output(Host("nas", "admin@nas"), sections, cfg)
        self.assertEqual(report["volumes"]["vg0/data"]["mountpoint"], "/srv/data")


class EvaluateTests(unittest.TestCase):
    def volume(self, **overrides):
        base = {
            "key": "vg0/data",
            "vg": "vg0",
            "lv": "data",
            "kind": "lv",
            "active": True,
            "partial": False,
            "use_percent": 50.0,
            "data_percent": None,
            "metadata_percent": None,
            "reasons": [],
            "status": "ok",
        }
        base.update(overrides)
        return base

    def test_thresholds(self):
        cfg = make_config()
        warning = evaluate_volume(self.volume(use_percent=85.0), cfg, "nas")
        self.assertEqual(warning["status"], "warning")
        critical = evaluate_volume(self.volume(use_percent=95.0), cfg, "nas")
        self.assertEqual(critical["status"], "critical")
        ok = evaluate_volume(self.volume(use_percent=79.9), cfg, "nas")
        self.assertEqual(ok["status"], "ok")

    def test_override(self):
        cfg = make_config(overrides={"vg0/data": __import__("lvmon.config", fromlist=["Thresholds"]).Thresholds(50, 60)})
        result = evaluate_volume(self.volume(use_percent=55.0), cfg, "nas")
        self.assertEqual(result["status"], "warning")

    def test_thin_pool(self):
        cfg = make_config()
        result = evaluate_volume(
            self.volume(kind="thin-pool", use_percent=None, data_percent=92.0, metadata_percent=10.0),
            cfg,
            "nas",
        )
        self.assertEqual(result["status"], "critical")
        self.assertIn("thin pool data", result["reasons"][0])

    def test_snapshot_cow(self):
        cfg = make_config()
        result = evaluate_volume(
            self.volume(kind="snapshot", use_percent=None, data_percent=85.0), cfg, "nas"
        )
        self.assertEqual(result["status"], "warning")

    def test_partial_lv_is_critical(self):
        cfg = make_config()
        result = evaluate_volume(
            self.volume(partial=True, attr="-wi-a-p---"), cfg, "nas"
        )
        self.assertEqual(result["status"], "critical")
        self.assertTrue(any("partial" in reason for reason in result["reasons"]))


class InventoryTests(unittest.TestCase):
    def test_inventory_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hosts.txt"
            path.write_text(
                "# comment\n"
                "nas admin@192.168.1.20\n"
                "db admin@db.local sudo\n"
                "pi admin@192.168.1.10:2222\n",
                encoding="utf-8",
            )
            hosts = load_inventory(path, include_local=True)
            self.assertEqual([host.name for host in hosts], ["local", "nas", "db", "pi"])
            self.assertTrue(hosts[0].is_local)
            self.assertTrue(hosts[2].sudo)
            self.assertEqual(hosts[3].target, "admin@192.168.1.10:2222")

    def test_duplicate_names_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hosts.txt"
            path.write_text("nas host1\nnas host2\n", encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_inventory(path, include_local=False)

    def test_bad_target_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hosts.txt"
            path.write_text("nas -oProxyCommand=evil\n", encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_inventory(path, include_local=False)


class ConfigTests(unittest.TestCase):
    def test_load_config_resolves_paths_and_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "hosts.txt").write_text("nas admin@nas sudo\n", encoding="utf-8")
            config_path = base / "config.toml"
            config_path.write_text(
                """
[monitor]
warning_percent = 70
critical_percent = 85
inventory = "hosts.txt"
state_file = "var/state.json"
thin_pool_warning_percent = 75
include_local = false

[overrides."vg0/root"]
warning_percent = 60
critical_percent = 80

[email]
enabled = true
host = "smtp.example.com"
from = "lvmon@example.com"
to = ["a@example.com", "b@example.com"]

[webhook]
enabled = true
url = "https://example.com/hook"
format = "slack"

[web]
port = 9999
""",
                encoding="utf-8",
            )
            cfg = load_config(config_path)
            self.assertEqual(cfg.warning, 70)
            self.assertEqual(cfg.critical, 85)
            self.assertEqual(cfg.thin_warning, 75)
            self.assertEqual(cfg.state_file, base / "var" / "state.json")
            self.assertFalse(cfg.include_local)
            self.assertEqual([host.name for host in cfg.hosts], ["nas"])
            self.assertTrue(cfg.hosts[0].sudo)
            self.assertEqual(cfg.thresholds_for("nas", "vg0", "root").warning, 60)
            self.assertEqual(cfg.thresholds_for("nas", "vg1", "data").warning, 70)
            self.assertTrue(cfg.email.enabled)
            self.assertEqual(len(cfg.email.recipients), 2)
            self.assertTrue(cfg.webhook.enabled)
            self.assertEqual(cfg.web_port, 9999)

    def test_invalid_threshold_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(
                "[monitor]\nwarning_percent = 95\ncritical_percent = 90\n", encoding="utf-8"
            )
            with self.assertRaises(ConfigError):
                load_config(path)

    def test_email_requires_recipients(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(
                "[email]\nenabled = true\nhost = 'smtp.example.com'\nfrom = 'a@b.c'\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_config(path)


class CollectNonLvmTests(unittest.TestCase):
    def test_include_non_lvm_adds_boot_filesystem(self):
        cfg = make_config(include_non_lvm=True)
        report = parse_host_output(Host("nas", "admin@nas"), fixture_sections(), cfg)
        self.assertIn("fs:/boot", report["volumes"])
        self.assertFalse(report["volumes"]["fs:/boot"]["is_lvm"])
        self.assertAlmostEqual(report["volumes"]["fs:/boot"]["use_percent"], 20.0)


class StateTests(unittest.TestCase):
    def make_report(self, status="warning", percent=85.0, with_volume=True):
        volumes = {}
        if with_volume:
            volumes["vg0/data"] = {
                "key": "vg0/data",
                "vg": "vg0",
                "lv": "data",
                "kind": "lv",
                "device": "/dev/mapper/vg0-data",
                "mountpoint": "/srv/data",
                "size": 1000,
                "fs_total": 1000,
                "fs_used": int(percent * 10),
                "fs_avail": 1000 - int(percent * 10),
                "use_percent": percent,
                "data_percent": None,
                "metadata_percent": None,
                "status": status,
                "reasons": [f"filesystem {percent:.1f}% used"] if status != "ok" else [],
                "monitored": True,
                "is_lvm": True,
                "stale": False,
                "missing": False,
                "active": True,
                "partial": False,
                "note": None,
            }
        return {
            "name": "nas",
            "target": "admin@nas",
            "is_local": False,
            "ok": True,
            "error": None,
            "note": None,
            "lvm_available": True,
            "lvm_detected": True,
            "os": "Debian",
            "checked_at": "2026-01-01T00:00:00Z",
            "duration_ms": 10,
            "status": status,
            "counts": {"ok": 0, "warning": 1, "critical": 0, "unknown": 0},
            "volumes": volumes,
            "vgs": [],
            "pvs": [],
        }

    def test_alert_dedupe_and_recovery(self):
        cfg = make_config(renotify_minutes=60)
        state = {"version": 1, "hosts": {}, "history": []}
        t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

        events = apply_reports(state, [self.make_report("warning")], cfg, now=t0)
        self.assertEqual([event["type"] for event in events], ["alert"])
        self.assertEqual(events[0]["severity"], "warning")

        events = apply_reports(
            state, [self.make_report("warning")], cfg, now=t0 + timedelta(minutes=5)
        )
        self.assertEqual(events, [])

        events = apply_reports(
            state, [self.make_report("warning")], cfg, now=t0 + timedelta(minutes=61)
        )
        self.assertEqual([event["type"] for event in events], ["reminder"])

        events = apply_reports(
            state, [self.make_report("critical", 95.0)], cfg, now=t0 + timedelta(minutes=62)
        )
        self.assertEqual([event["type"] for event in events], ["alert"])
        self.assertEqual(events[0]["severity"], "critical")

        events = apply_reports(
            state, [self.make_report("ok", 60.0)], cfg, now=t0 + timedelta(minutes=63)
        )
        self.assertEqual([event["type"] for event in events], ["recovery"])
        self.assertEqual(events[0]["previous"], "critical")

    def test_missing_volume_alert_and_return(self):
        cfg = make_config(renotify_minutes=60)
        state = {"version": 1, "hosts": {}, "history": []}
        t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

        apply_reports(state, [self.make_report("ok", 50.0)], cfg, now=t0)
        events = apply_reports(
            state, [self.make_report(with_volume=False)], cfg, now=t0 + timedelta(minutes=5)
        )
        self.assertEqual([event["type"] for event in events], ["missing"])
        self.assertEqual(state["hosts"]["nas"]["volumes"]["vg0/data"]["status"], "missing")

        events = apply_reports(
            state, [self.make_report("ok", 50.0)], cfg, now=t0 + timedelta(minutes=10)
        )
        self.assertEqual([event["type"] for event in events], ["recovery"])

    def test_host_unreachable_and_recovery(self):
        cfg = make_config()
        state = {"version": 1, "hosts": {}, "history": []}
        t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        report = self.make_report("ok", 20.0)
        apply_reports(state, [report], cfg, now=t0)

        down = self.make_report("critical", 0)
        down["ok"] = False
        down["error"] = "ssh: connect to host nas port 22: Connection refused"
        events = apply_reports(state, [down], cfg, now=t0 + timedelta(minutes=1))
        self.assertEqual([event["type"] for event in events], ["alert"])
        self.assertEqual(events[0]["host"], "nas")
        self.assertIsNone(events[0]["volume"])
        self.assertTrue(state["hosts"]["nas"]["volumes"]["vg0/data"]["stale"])

        events = apply_reports(
            state, [self.make_report("ok", 20.0)], cfg, now=t0 + timedelta(minutes=2)
        )
        self.assertEqual([event["type"] for event in events], ["recovery"])


class MessageTests(unittest.TestCase):
    def event(self):
        return {
            "time": "2026-01-01T12:00:00Z",
            "host": "nas",
            "volume": "vg0/data",
            "type": "alert",
            "severity": "critical",
            "previous": "warning",
            "summary": "filesystem 92.4% used",
            "details": {
                "percent": 92.4,
                "data_percent": None,
                "device": "/dev/mapper/vg0-data",
                "mountpoint": "/srv/data",
                "fs_total": 1000,
                "fs_used": 924,
                "fs_avail": 76,
                "reasons": ["filesystem 92.4% used (warning 80%, critical 90%)"],
                "kind": "lv",
            },
        }

    def test_titles(self):
        event = self.event()
        self.assertIn("[CRITICAL]", format_event_title(event))
        self.assertIn("nas vg0/data", format_event_title(event))
        self.assertIn("92.4%", format_subject(event))

    def test_message_body(self):
        body = format_event_message(self.event())
        self.assertIn("Mounted:   /srv/data", body)
        self.assertIn("92.4% used", body)
        self.assertIn("Reasons:", body)

    def test_webhook_generic_payload(self):
        cfg = make_config()
        cfg.webhook.format = "generic"
        _, _, payload = _webhook_payload(self.event(), cfg)
        data = json.loads(payload)
        self.assertEqual(data["severity"], "critical")
        self.assertEqual(data["host"], "nas")
        self.assertEqual(data["volume"], "vg0/data")
        self.assertIn("message", data)

    def test_webhook_slack_and_ntfy(self):
        cfg = make_config()
        cfg.webhook.format = "slack"
        _, _, payload = _webhook_payload(self.event(), cfg)
        self.assertIn("text", json.loads(payload))

        cfg.webhook.format = "ntfy"
        _, headers, payload = _webhook_payload(self.event(), cfg)
        self.assertEqual(headers["Priority"], "5")
        self.assertIn(b"CRITICAL", payload)


class DemoTests(unittest.TestCase):
    def test_demo_state_shape(self):
        state = demo_state()
        self.assertTrue(state["demo"])
        self.assertEqual(set(state["hosts"]), {"nas", "pi", "db"})
        self.assertTrue(state["history"])
        statuses = {
            volume["status"]
            for host in state["hosts"].values()
            for volume in host["volumes"].values()
        }
        self.assertIn("critical", statuses)
        self.assertIn("warning", statuses)
        self.assertIn("ok", statuses)
        epochs = [event["epoch"] for event in state["history"]]
        self.assertEqual(epochs, sorted(epochs, reverse=True))


if __name__ == "__main__":
    unittest.main()
