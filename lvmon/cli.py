"""Command line interface for LVM Watch."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import __version__
from .collect import collect_all
from .config import Config, ConfigError, load_config
from .engine import CheckBusy, run_check, summarise_reports
from .evaluate import evaluate_report
from .messages import (
    format_event_message,
    format_event_title,
    format_subject,
)
from .notify import deliver_events, make_test_event
from .state import StateError, load_state
from .util import fmt_age, fmt_bytes, parse_iso, utcnow

LOGGER = logging.getLogger("lvmon")

STATUS_COLORS = {
    "ok": "\033[32m",
    "warning": "\033[33m",
    "critical": "\033[31m",
    "missing": "\033[35m",
    "unknown": "\033[90m",
}
RESET = "\033[0m"


def _use_color() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _status(value: str) -> str:
    if _use_color() and value in STATUS_COLORS:
        return f"{STATUS_COLORS[value]}{value}{RESET}"
    return value


def _table(headers: list[str], rows: list[list[str]]) -> str:
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(str(cell)))
    lines = []
    header_line = "  ".join(str(cell).ljust(widths[index]) for index, cell in enumerate(headers))
    lines.append(header_line.rstrip())
    lines.append("  ".join("-" * width for width in widths).rstrip())
    for row in rows:
        lines.append(
            "  ".join(str(cell).ljust(widths[index]) for index, cell in enumerate(row)).rstrip()
        )
    return "\n".join(lines)


def setup_logging(cfg: Config, verbose: int = 0, quiet: bool = False) -> None:
    LOGGER.handlers.clear()
    LOGGER.setLevel(logging.DEBUG)
    LOGGER.propagate = False
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s")

    try:
        cfg.log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            cfg.log_file, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        file_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
        file_handler.setFormatter(formatter)
        LOGGER.addHandler(file_handler)
    except OSError:
        pass

    console = logging.StreamHandler(sys.stderr)
    if verbose >= 2:
        console.setLevel(logging.DEBUG)
    elif verbose == 1:
        console.setLevel(logging.INFO)
    else:
        console.setLevel(logging.ERROR if quiet else logging.WARNING)
    console.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    LOGGER.addHandler(console)


def _print_host_volumes(reports: list[dict]) -> None:
    for report in reports:
        if not report.get("ok"):
            print(f"\n{report['name']} ({report['target']}) - ERROR: {report.get('error')}")
            continue
        lvm_note = (
            f"{len(report.get('vgs', []))} VG(s), {len(report.get('pvs', []))} PV(s), "
            f"{len([v for v in report.get('volumes', {}).values() if v.get('is_lvm')])} LV(s)"
            if report.get("lvm_available")
            else (report.get("note") or "LVM not available")
        )
        os_note = f" - {report['os']}" if report.get("os") else ""
        print(f"\n{report['name']} ({report['target']}){os_note}")
        print(f"  {lvm_note}")

        for vg in report.get("vgs", []):
            if vg.get("used_percent") is not None:
                print(
                    f"  VG {vg['vg_name']}: {fmt_bytes(vg['size'])}, "
                    f"{fmt_bytes(vg['free'])} free ({vg['used_percent']:.1f}% allocated)"
                )
            else:
                print(f"  VG {vg['vg_name']}: {fmt_bytes(vg['size'])}")
        for pv in report.get("pvs", []):
            print(f"  PV {pv['pv_name']} -> {pv['vg_name'] or '(unused)'}: {fmt_bytes(pv['size'])}")

        volumes = list((report.get("volumes") or {}).values())
        if not volumes:
            continue
        rows = []
        for volume in volumes:
            percent = volume.get("use_percent")
            if percent is None and volume.get("data_percent") is not None:
                percent = volume["data_percent"]
            rows.append(
                [
                    volume["key"],
                    volume.get("kind", "lv"),
                    fmt_bytes(volume.get("size")),
                    volume.get("mountpoint") or "-",
                    f"{percent:.1f}%" if percent is not None else "-",
                    _status(volume.get("status", "unknown")),
                ]
            )
        print("  " + _table(["VOLUME", "TYPE", "SIZE", "MOUNT", "USED", "STATUS"], rows).replace("\n", "\n  "))


def cmd_init(args) -> int:
    explicit = args.config or str(Path.cwd() / "config.toml")
    target = Path(explicit).expanduser()
    if target.exists() and not args.force:
        print(f"lvmon: {target} already exists (use --force to overwrite)")
        return 1
    template = Path(__file__).with_name("config.example.toml").read_text(encoding="utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(template, encoding="utf-8")
    os.chmod(target, 0o600)

    inventory = target.parent / "hosts.txt"
    if not inventory.exists():
        inventory.write_text(
            "# LVM Watch inventory\n"
            "# One host per line: <name> <ssh-target> [sudo]\n"
            "# `local` checks the machine running lvmon itself.\n"
            "\n"
            "local local\n"
            "# nas  admin@192.168.1.20\n"
            "# db   admin@db.example.lan sudo\n",
            encoding="utf-8",
        )
    print(f"Created {target} and {inventory}")
    print("\nNext steps:")
    print(f"  1. Edit {inventory} to list your hosts.")
    print(f"  2. Edit {target} to set thresholds and alert channels.")
    print("  3. Run: lvmon --config " + str(target) + " detect")
    print("  4. Run: lvmon --config " + str(target) + " check")
    print("  5. Run: lvmon --config " + str(target) + " serve")
    return 0


def cmd_detect(args) -> int:
    cfg = load_config(args.config)
    setup_logging(cfg, args.verbose)
    reports = collect_all(cfg, args.hosts.split(",") if args.hosts else None)
    for report in reports:
        evaluate_report(report, cfg)
    if args.json:
        print(json.dumps({"hosts": reports}, indent=2))
    else:
        _print_host_volumes(reports)
    return 2 if any(not report.get("ok") for report in reports) else 0


def _print_check_summary(result) -> None:
    reports = result.reports
    counts = summarise_reports(reports)
    print(
        f"LVM Watch check - {result.state.get('last_check', '')} "
        f"({result.duration_seconds:.2f}s)"
    )
    rows = []
    for report in reports:
        volumes = list((report.get("volumes") or {}).values())
        worst = report.get("status", "unknown")
        worst_volume = ""
        for volume in volumes:
            if volume.get("status") == worst and volume.get("status") != "ok":
                percent = volume.get("use_percent")
                if percent is None:
                    percent = volume.get("data_percent")
                worst_volume = volume["key"] + (f" {percent:.1f}%" if percent is not None else "")
                break
        rows.append(
            [
                report["name"],
                _status(worst),
                str(len(volumes)),
                worst_volume or "-",
                report.get("error") or report.get("note") or "",
            ]
        )
    print(_table(["HOST", "STATUS", "VOLUMES", "WORST", "NOTE"], rows))
    print(
        f"{counts['hosts']} host(s), {counts['volumes']} volume(s): "
        f"{counts['ok']} ok, {counts['warning']} warning, {counts['critical']} critical"
    )
    if result.events:
        print("\nEvents:")
        for event in result.events:
            print(f"  {format_event_title(event)} - {event.get('summary', '')}")


def cmd_check(args) -> int:
    cfg = load_config(args.config)
    setup_logging(cfg, args.verbose, args.quiet)
    try:
        result = run_check(
            cfg,
            args.hosts.split(",") if args.hosts else None,
            notify=not args.no_notify,
            logger=LOGGER,
        )
    except CheckBusy as exc:
        print(f"lvmon: check skipped: {exc}", file=sys.stderr)
        return 3
    if args.json:
        print(
            json.dumps(
                {
                    "exit_code": result.exit_code,
                    "duration_seconds": result.duration_seconds,
                    "metrics": result.metrics,
                    "events": result.events,
                    "hosts": result.reports,
                    "summary": summarise_reports(result.reports),
                },
                indent=2,
            )
        )
    elif not args.quiet:
        _print_check_summary(result)
        if result.state_error:
            print(f"warning: {result.state_error}", file=sys.stderr)
    elif result.events:
        for event in result.events:
            print(format_event_message(event))
            print()
    return result.exit_code


def _print_state(state: dict, history_limit: int = 10) -> None:
    last_check = state.get("last_check")
    if not last_check:
        print("No checks recorded yet. Run `lvmon check` first.")
        return
    age = None
    moment = parse_iso(last_check)
    if moment:
        age = fmt_age((utcnow() - moment).total_seconds())
    print(f"Last check: {last_check} ({age})")
    metrics = state.get("metrics") or {}
    if metrics:
        parts = []
        for key, label in (
            ("state_load_seconds", "load"),
            ("collect_seconds", "collect"),
            ("evaluate_seconds", "evaluate"),
            ("state_apply_seconds", "apply"),
            ("notify_seconds", "notify"),
            ("save_seconds", "save"),
        ):
            value = metrics.get(key)
            if value is not None:
                parts.append(f"{label} {float(value):.2f}s")
        total = metrics.get("total_seconds")
        if total is not None:
            parts.append(f"total {float(total):.2f}s")
        if parts:
            print("Metrics: " + ", ".join(parts))
    reports = list((state.get("hosts") or {}).values())
    rows = []
    for report in reports:
        volumes = list((report.get("volumes") or {}).values())
        worst = report.get("status") or ("critical" if not report.get("ok") else "ok")
        rows.append(
            [
                report.get("name", "?"),
                _status(worst),
                str(len(volumes)),
                report.get("checked_at", ""),
                report.get("error") or report.get("note") or "",
            ]
        )
    if rows:
        print(_table(["HOST", "STATUS", "VOLUMES", "CHECKED", "NOTE"], rows))
    history = state.get("history") or []
    if history and history_limit:
        print("\nRecent events:")
        for event in history[-history_limit:]:
            print(f"  {format_event_title(event)} - {event.get('summary', '')}")


def cmd_status(args) -> int:
    cfg = load_config(args.config)
    try:
        state = load_state(cfg.state_file)
    except StateError as exc:
        print(f"lvmon: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(state, indent=2))
        return 0
    _print_state(state, args.limit)
    return 0


def cmd_serve(args) -> int:
    cfg = load_config(args.config)
    setup_logging(cfg, args.verbose)
    from .web import serve

    interval = cfg.web_interval if args.interval is None else args.interval

    if args.check_on_start and not args.demo:
        LOGGER.info("running a check before starting the dashboard")
        try:
            run_check(cfg, notify=False, logger=LOGGER)
        except Exception as exc:
            LOGGER.error("startup check failed: %s", exc)

    try:
        server = serve(
            cfg,
            host=args.host,
            port=args.port,
            demo=args.demo,
            interval=interval,
            logger=LOGGER,
        )
    except OSError as exc:
        print(f"lvmon: cannot bind dashboard: {exc}", file=sys.stderr)
        return 2

    host, port = server.server_address[:2]
    print(f"LVM Watch dashboard: http://{host}:{port}")
    if args.demo:
        print("Demo mode: showing synthetic data, checks are disabled.")
    if interval:
        print(f"Built-in scheduler: every {interval}s")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        server.server_close()
    return 0


def cmd_test_alert(args) -> int:
    cfg = load_config(args.config)
    setup_logging(cfg, args.verbose)
    event = make_test_event()
    print(format_subject(event))
    print()
    print(format_event_message(event))
    print()
    if not cfg.email.enabled and not cfg.webhook.enabled:
        print("No alert channels are enabled in the config (email.enabled / webhook.enabled).")
        return 1
    delivery = deliver_events([event], cfg, logger=LOGGER)
    print(f"email: {delivery['email']}")
    print(f"webhook: {delivery['webhook']}")
    return 0 if "sent" in (delivery["email"], delivery["webhook"]) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lvmon",
        description="Detect LVM volumes and alert when disk usage crosses a threshold.",
    )
    parser.add_argument("--config", "-c", help="path to config.toml")
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument(
        "-v", "--verbose", action="count", default=0, help="increase logging verbosity"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="create a starter config and inventory")
    init.add_argument("--force", action="store_true", help="overwrite an existing config")
    init.set_defaults(func=cmd_init)

    detect = sub.add_parser("detect", help="show detected LVM topology and usage")
    detect.add_argument("--hosts", help="comma-separated host names from the inventory")
    detect.add_argument("--json", action="store_true", help="print raw JSON")
    detect.set_defaults(func=cmd_detect)

    check = sub.add_parser("check", help="collect, evaluate and send alerts")
    check.add_argument("--hosts", help="check only these comma-separated host names")
    check.add_argument("--no-notify", action="store_true", help="do not send email or webhook")
    check.add_argument("--json", action="store_true", help="print machine-readable JSON")
    check.add_argument("--quiet", "-q", action="store_true", help="only print alert events")
    check.set_defaults(func=cmd_check)

    status = sub.add_parser("status", help="show the last saved check result")
    status.add_argument("--json", action="store_true", help="print the raw state JSON")
    status.add_argument("--limit", type=int, default=10, help="number of history events to show")
    status.set_defaults(func=cmd_status)

    serve = sub.add_parser("serve", help="run the web dashboard")
    serve.add_argument("--host", help="bind address (default from config: 127.0.0.1)")
    serve.add_argument("--port", type=int, help="bind port (default from config: 8787)")
    serve.add_argument("--demo", action="store_true", help="serve synthetic data")
    serve.add_argument(
        "--interval",
        type=int,
        help="run a check every N seconds inside the dashboard (0 disables)",
    )
    serve.add_argument(
        "--check-on-start", action="store_true", help="run a check before serving"
    )
    serve.set_defaults(func=cmd_serve)

    test = sub.add_parser("test-alert", help="send a test alert through configured channels")
    test.set_defaults(func=cmd_test_alert)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"lvmon: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"lvmon: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
