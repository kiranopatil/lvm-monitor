"""Small read-only-ish HTTP dashboard for LVM Watch."""

from __future__ import annotations

import gzip
import json
import math
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .config import Config
from .demo import demo_state
from .engine import CheckBusy, run_check
from .state import StateError, load_state, new_state
from .util import iso_now

INDEX_PATH = Path(__file__).with_name("web") / "index.html"
DEFAULT_HISTORY_LIMIT = 50
GZIP_MIN_BYTES = 1024


def _meta(cfg: Config, demo: bool, state_error: str | None = None, extra: dict | None = None) -> dict:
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
        "refresh_seconds": cfg.web_refresh_seconds,
        "min_check_interval": cfg.web_min_check_interval,
        "history_size": cfg.history_size,
        "config": str(cfg.path) if cfg.path else None,
        "inventory": str(cfg.inventory),
        "state_file": str(cfg.state_file),
        "server_time": iso_now(),
    }
    if state_error:
        meta["state_error"] = state_error
    if extra:
        meta.update(extra)
    return meta


def _history_window(state: dict, limit: int, offset: int) -> tuple[list[dict], int, bool]:
    """Return the newest ``limit`` events, skipping ``offset`` from the end."""
    history = state.get("history") or []
    total = len(history)
    end = max(0, total - max(0, offset))
    start = max(0, end - max(0, limit))
    return history[start:end], total, start > 0


def _state_with_history(state: dict, limit: int, offset: int) -> tuple[dict, int, bool]:
    events, total, has_more = _history_window(state, limit, offset)
    trimmed = dict(state)
    trimmed["history"] = events
    return trimmed, total, has_more


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, cfg: Config, demo: bool = False, logger=None):
        super().__init__(address, DashboardHandler)
        self.cfg = cfg
        self.demo = demo
        self.logger = logger
        self.check_lock = threading.Lock()
        self.min_check_interval = cfg.web_min_check_interval
        self.refresh_seconds = cfg.web_refresh_seconds

        self.template: str | None = None
        try:
            self.template = INDEX_PATH.read_text(encoding="utf-8")
        except OSError as exc:
            if logger:
                logger.error("web: cannot read dashboard template: %s", exc)

        self.state_cache_key = None
        self.state_cache: tuple[dict, str | None] | None = None
        self.cache_lock = threading.Lock()

        self.check_state_lock = threading.Lock()
        self.check_state = {
            "running": False,
            "started_at": None,
            "finished_at": None,
            "duration_seconds": None,
            "events": 0,
            "error": None,
            "last_manual_start": 0.0,
        }

    def check_snapshot(self) -> dict:
        with self.check_state_lock:
            snapshot = dict(self.check_state)
        snapshot.pop("last_manual_start", None)
        return snapshot

    def start_check(self, *, manual: bool = True) -> tuple[str, int]:
        """Start a background check. Returns (status, retry_after_seconds)."""
        now = time.monotonic()
        with self.check_state_lock:
            if self.check_state["running"]:
                return "running", 0
            if manual and self.min_check_interval > 0:
                elapsed = now - self.check_state["last_manual_start"]
                wait = self.min_check_interval - elapsed
                if wait > 0:
                    return "rate_limited", int(math.ceil(wait))
            if not self.check_lock.acquire(blocking=False):
                return "running", 0
            self.check_state.update(
                running=True,
                started_at=iso_now(),
                finished_at=None,
                duration_seconds=None,
                events=0,
                error=None,
            )
            if manual:
                self.check_state["last_manual_start"] = now

        thread = threading.Thread(
            target=self._check_worker,
            name="lvmon-check-worker",
            daemon=True,
        )
        try:
            thread.start()
        except Exception as exc:  # pragma: no cover - defensive
            with self.check_state_lock:
                self.check_state.update(running=False, error=f"cannot start check: {exc}")
            self.check_lock.release()
            return "failed", 0
        return "started", 0

    def _check_worker(self) -> None:
        try:
            result = run_check(
                self.cfg, notify=True, logger=self.logger, lock_timeout=0
            )
            with self.check_state_lock:
                self.check_state.update(
                    running=False,
                    finished_at=iso_now(),
                    duration_seconds=result.duration_seconds,
                    events=len(result.events),
                    error=None,
                )
        except CheckBusy:
            with self.check_state_lock:
                self.check_state.update(
                    running=False,
                    finished_at=iso_now(),
                    error="another check is already running",
                )
            if self.logger:
                self.logger.warning("web: check skipped, another check is running")
        except Exception as exc:  # pragma: no cover - defensive
            with self.check_state_lock:
                self.check_state.update(
                    running=False,
                    finished_at=iso_now(),
                    error=f"check failed: {exc}",
                )
            if self.logger:
                self.logger.exception("web: check failed")
        finally:
            self.check_lock.release()


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "lvmon/1.0"

    def log_message(self, fmt, *args):  # route to our logger at debug level
        if getattr(self.server, "logger", None):
            self.server.logger.debug("web: " + fmt, *args)

    def _accepts_gzip(self) -> bool:
        return "gzip" in self.headers.get("Accept-Encoding", "").lower()

    def _send_body(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        extra = dict(headers or {})
        if len(body) >= GZIP_MIN_BYTES and self._accepts_gzip():
            body = gzip.compress(body, compresslevel=6)
            extra["Content-Encoding"] = "gzip"
        extra.setdefault("Vary", "Accept-Encoding")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for name, value in extra.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(
        self,
        payload: dict,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        self._send_body(body, "application/json; charset=utf-8", status, headers)

    def _send_html(self) -> None:
        template = self.server.template
        if template is None:
            self._send_json({"error": "dashboard asset missing"}, 500)
            return
        state, error = self._load_state_payload()
        limit = min(DEFAULT_HISTORY_LIMIT, self.server.cfg.history_size)
        state, total, has_more = _state_with_history(state, limit, 0)
        bootstrap = {
            "state": state,
            "meta": _meta(
                self.server.cfg,
                self.server.demo,
                error,
                {
                    "history_total": total,
                    "history_limit": limit,
                    "history_offset": 0,
                    "history_has_more": has_more,
                    "check": self.server.check_snapshot(),
                },
            ),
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
        self._send_body(body, "text/html; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send_html()
            return
        if path == "/api/state":
            self._handle_state()
            return
        if path == "/api/history":
            self._handle_history()
            return
        if path == "/api/check":
            self._handle_check_status()
            return
        if path == "/api/health":
            self._send_json(
                {
                    "status": "ok",
                    "demo": self.server.demo,
                    "check": self.server.check_snapshot(),
                }
            )
            return
        self._send_json({"error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        path = self.path.split("?", 1)[0]
        if path == "/api/check":
            self._handle_check()
            return
        self._send_json({"error": "not found"}, 404)

    def _history_params(self) -> tuple[int, int]:
        query = parse_qs(urlsplit(self.path).query)

        def number(name: str, default: int) -> int:
            try:
                return max(0, int(query.get(name, [default])[0]))
            except (TypeError, ValueError):
                return default

        limit = min(number("limit", DEFAULT_HISTORY_LIMIT), self.server.cfg.history_size)
        return limit, number("offset", 0)

    def _load_state_payload(self) -> tuple[dict, str | None]:
        if self.server.demo:
            return demo_state(), None

        key = None
        try:
            stat = self.server.cfg.state_file.stat()
            key = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        except OSError:
            pass

        if key is not None:
            with self.server.cache_lock:
                if self.server.state_cache_key == key and self.server.state_cache is not None:
                    return self.server.state_cache

        try:
            state, error = load_state(self.server.cfg.state_file), None
        except StateError as exc:
            if self.server.logger:
                self.server.logger.error("web: %s", exc)
            state, error = new_state(), str(exc)

        if key is not None:
            with self.server.cache_lock:
                self.server.state_cache_key = key
                self.server.state_cache = (state, error)
        return state, error

    def _handle_state(self) -> None:
        state, error = self._load_state_payload()
        limit, offset = self._history_params()
        state, total, has_more = _state_with_history(state, limit, offset)
        self._send_json(
            {
                "state": state,
                "meta": _meta(
                    self.server.cfg,
                    self.server.demo,
                    error,
                    {
                        "history_total": total,
                        "history_limit": limit,
                        "history_offset": offset,
                        "history_has_more": has_more,
                        "check": self.server.check_snapshot(),
                    },
                ),
            }
        )

    def _handle_history(self) -> None:
        state, error = self._load_state_payload()
        limit, offset = self._history_params()
        events, total, has_more = _history_window(state, limit, offset)
        self._send_json(
            {
                "events": events,
                "total": total,
                "limit": limit,
                "offset": offset,
                "has_more": has_more,
                "error": error,
            }
        )

    def _handle_check_status(self) -> None:
        self._send_json(
            {
                "ok": True,
                "demo": self.server.demo,
                "check": self.server.check_snapshot(),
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

        status, retry_after = self.server.start_check(manual=True)
        if status == "rate_limited":
            self._send_json(
                {
                    "ok": False,
                    "error": f"check rate limited; retry in {retry_after}s",
                    "retry_after": retry_after,
                    "check": self.server.check_snapshot(),
                },
                HTTPStatus.TOO_MANY_REQUESTS,
                {"Retry-After": str(retry_after)},
            )
            return
        if status != "started":
            self._send_json(
                {
                    "ok": False,
                    "error": "a check is already running",
                    "check": self.server.check_snapshot(),
                },
                HTTPStatus.CONFLICT,
            )
            return

        self._send_json(
            {
                "ok": True,
                "status": "started",
                "check": self.server.check_snapshot(),
                "meta": _meta(cfg, False),
            },
            HTTPStatus.ACCEPTED,
        )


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
                status, _ = server.start_check(manual=False)
                if status == "started" and logger:
                    logger.debug("scheduled check started")
                elif status != "started" and logger:
                    logger.debug("scheduled check skipped: %s", status)

        thread = threading.Thread(target=loop, name="lvmon-scheduler", daemon=True)
        thread.start()

    return server
