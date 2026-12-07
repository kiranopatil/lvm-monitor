"""Small read-only-ish HTTP dashboard for LVM Watch."""

from __future__ import annotations

import json
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .config import Config
from .demo import demo_state
from .engine import run_check
from .state import StateError, load_state, new_state
from .util import iso_now

INDEX_PATH = Path(__file__).with_name("web") / "index.html"


def _meta(cfg: Config, demo: bool, state_error: str | None = None) -> dict:
    meta = {
        "warning": cfg.warning,
        "critical": cfg.critical,
        "thin_warning": cfg.thin_warning,
        "thin_critical": cfg.thin_critical,
        "snapshot_warning": cfg.snapshot_warning,
        "snapshot_critical": cfg.snapshot_critical,
        "renotify_minutes": cfg.renotify_minutes,
        "demo": demo,
        "interval": cfg.web_interval,
        "config": str(cfg.path) if cfg.path else None,
        "inventory": str(cfg.inventory),
        "state_file": str(cfg.state_file),
        "server_time": iso_now(),
    }
    if state_error:
        meta["state_error"] = state_error
    return meta


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, cfg: Config, demo: bool = False, logger=None):
        super().__init__(address, DashboardHandler)
        self.cfg = cfg
        self.demo = demo
        self.logger = logger
        self.check_lock = threading.Lock()


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "lvmon/1.0"

    def log_message(self, fmt, *args):  # route to our logger at debug level
        if getattr(self.server, "logger", None):
            self.server.logger.debug("web: " + fmt, *args)

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self) -> None:
        try:
            template = INDEX_PATH.read_text(encoding="utf-8")
        except OSError:
            self._send_json({"error": "dashboard asset missing"}, 500)
            return
        state, error = self._load_state_payload()
        bootstrap = {
            "state": state,
            "meta": _meta(self.server.cfg, self.server.demo, error),
        }
        encoded = (
            json.dumps(bootstrap)
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )
        body = template.replace('"__LVMON_BOOTSTRAP__"', encoded).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send_html()
            return
        if path == "/api/state":
            self._handle_state()
            return
        if path == "/api/health":
            self._send_json({"status": "ok", "demo": self.server.demo})
            return
        self._send_json({"error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        path = self.path.split("?", 1)[0]
        if path == "/api/check":
            self._handle_check()
            return
        self._send_json({"error": "not found"}, 404)

    def _load_state_payload(self) -> tuple[dict, str | None]:
        if self.server.demo:
            return demo_state(), None
        try:
            return load_state(self.server.cfg.state_file), None
        except StateError as exc:
            if self.server.logger:
                self.server.logger.error("web: %s", exc)
            return new_state(), str(exc)

    def _handle_state(self) -> None:
        state, error = self._load_state_payload()
        self._send_json(
            {
                "state": state,
                "meta": _meta(self.server.cfg, self.server.demo, error),
            }
        )

    def _handle_check(self) -> None:
        cfg = self.server.cfg
        if self.server.demo:
            self._send_json(
                {
                    "ok": True,
                    "demo": True,
                    "events": 0,
                    "state": demo_state(),
                    "meta": _meta(cfg, True),
                    "message": "Demo mode - run `lvmon serve` without --demo to check real hosts.",
                }
            )
            return

        if not self.server.check_lock.acquire(blocking=False):
            self._send_json({"error": "a check is already running"}, HTTPStatus.CONFLICT)
            return
        try:
            result = run_check(cfg, notify=True, logger=self.server.logger)
            self._send_json(
                {
                    "ok": True,
                    "events": len(result.events),
                    "state": result.state,
                    "meta": _meta(cfg, False),
                    "duration_seconds": result.duration_seconds,
                }
            )
        except Exception as exc:  # pragma: no cover - defensive
            if self.server.logger:
                self.server.logger.exception("web: check failed")
            self._send_json({"error": f"check failed: {exc}"}, 500)
        finally:
            self.server.check_lock.release()


def serve(
    cfg: Config,
    *,
    host: str | None = None,
    port: int | None = None,
    demo: bool = False,
    interval: int | None = None,
    logger=None,
):
    bind_host = host or cfg.web_host
    bind_port = port or cfg.web_port
    server = DashboardServer((bind_host, bind_port), cfg, demo=demo, logger=logger)
    effective_interval = cfg.web_interval if interval is None else interval

    if effective_interval and effective_interval > 0 and not demo:
        stop_event = threading.Event()

        def loop() -> None:
            while not stop_event.wait(effective_interval):
                if server.check_lock.acquire(blocking=False):
                    try:
                        run_check(cfg, notify=True, logger=logger)
                    except Exception:
                        if logger:
                            logger.exception("scheduled check failed")
                    finally:
                        server.check_lock.release()

        thread = threading.Thread(target=loop, name="lvmon-scheduler", daemon=True)
        thread.start()

    return server
