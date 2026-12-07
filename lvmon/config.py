"""Configuration and inventory loading."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

APP_NAME = "lvmon"

# Targets are passed to ssh as a single argv entry, but keep the inventory
# strict so a typo can never be interpreted as an ssh option or shell text.
_TARGET_RE = re.compile(r"^[A-Za-z0-9_.@:\[\]-]+$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

LOCAL_TARGETS = {"local", "localhost", "127.0.0.1", "::1", "local-machine"}


class ConfigError(Exception):
    """A user-facing configuration problem."""


@dataclass
class Host:
    name: str
    target: str
    sudo: bool = False

    @property
    def is_local(self) -> bool:
        return self.target.lower() in LOCAL_TARGETS


@dataclass
class Thresholds:
    warning: float
    critical: float


@dataclass
class EmailConfig:
    enabled: bool = False
    host: str = ""
    port: int = 587
    starttls: bool = True
    ssl: bool = False
    sender: str = ""
    recipients: list[str] = field(default_factory=list)
    username: str = ""
    password: str = ""
    password_env: str = "LVMON_SMTP_PASSWORD"
    timeout: int = 15
    retries: int = 1
    retry_backoff: float = 1.0

    def resolved_password(self) -> str:
        if self.password_env:
            value = os.environ.get(self.password_env)
            if value:
                return value
        return self.password


@dataclass
class WebhookConfig:
    enabled: bool = False
    url: str = ""
    # generic | slack | discord | ntfy
    format: str = "generic"
    timeout: int = 10
    retries: int = 2
    retry_backoff: float = 0.5
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class Config:
    path: Path | None
    base_dir: Path
    inventory: Path
    state_file: Path
    log_file: Path

    warning: float = 80.0
    critical: float = 90.0
    thin_warning: float = 80.0
    thin_critical: float = 90.0
    snapshot_warning: float = 80.0
    snapshot_critical: float = 90.0

    renotify_minutes: int = 360
    alert_on_missing: bool = True
    include_local: bool = True
    include_non_lvm: bool = False

    parallel: int = 8
    command_timeout: int = 30
    connect_timeout: int = 10
    history_size: int = 200
    lock_timeout: float = 10.0
    notify_workers: int = 4

    ssh_extra_options: list[str] = field(default_factory=list)
    ssh_multiplex: bool = False
    ssh_control_persist: int = 60
    hosts: list[Host] = field(default_factory=list)
    overrides: dict[str, Thresholds] = field(default_factory=dict)

    email: EmailConfig = field(default_factory=EmailConfig)
    webhook: WebhookConfig = field(default_factory=WebhookConfig)

    web_host: str = "127.0.0.1"
    web_port: int = 8787
    web_interval: int = 0
    web_refresh_seconds: int = 30
    web_min_check_interval: int = 10

    def thresholds_for(self, host: str, vg: str, lv: str) -> Thresholds:
        if host and f"{host}/{vg}/{lv}" in self.overrides:
            return self.overrides[f"{host}/{vg}/{lv}"]
        if f"{vg}/{lv}" in self.overrides:
            return self.overrides[f"{vg}/{lv}"]
        return Thresholds(self.warning, self.critical)


def resolve_config_path(explicit: str | Path | None = None) -> Path | None:
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("LVMON_CONFIG")
    if env:
        return Path(env).expanduser()
    candidates = [
        Path.cwd() / "config.toml",
        Path.home() / ".config" / APP_NAME / "config.toml",
        Path("/etc") / APP_NAME / "config.toml",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _table(data: dict, name: str) -> dict:
    value = data.get(name, {})
    return value if isinstance(value, dict) else {}


def _num(value, default: float, label: str) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{label} must be a number, got {value!r}") from exc


def _int(value, default: int, label: str) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{label} must be an integer, got {value!r}") from exc


def _bool(value, default: bool) -> bool:
    return default if value is None else bool(value)


def _string_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, list):
        return [str(item) for item in value]
    raise ConfigError(f"expected a string or list of strings, got {type(value).__name__}")


def load_inventory(path: Path, include_local: bool) -> list[Host]:
    hosts: list[Host] = []
    seen: set[str] = set()
    if path.is_file():
        for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            fields = line.split()
            name = fields[0]
            target = fields[1] if len(fields) > 1 else fields[0]
            flags = fields[2:] if len(fields) > 2 else []
            sudo = any(flag.lower() in {"sudo", "+sudo", "--sudo"} for flag in flags)

            if target.lower() in {"local", "localhost"}:
                target = "local"
            if not _NAME_RE.match(name):
                raise ConfigError(f"{path}:{lineno}: invalid host name {name!r}")
            if not _TARGET_RE.match(target):
                raise ConfigError(
                    f"{path}:{lineno}: invalid ssh target {target!r} "
                    "(allowed: letters, digits, . _ @ : [ ] -)"
                )
            if target.startswith("-"):
                raise ConfigError(f"{path}:{lineno}: ssh target may not start with '-'")
            if name in seen:
                raise ConfigError(f"{path}:{lineno}: duplicate host name {name!r}")
            seen.add(name)
            hosts.append(Host(name=name, target=target, sudo=sudo))

    if include_local and not any(host.is_local for host in hosts):
        name = "local"
        suffix = 2
        while name in seen:
            name = f"local-{suffix}"
            suffix += 1
        hosts.insert(0, Host(name=name, target="local"))
    return hosts


def _load_overrides(raw: dict, warning: float, critical: float) -> dict[str, Thresholds]:
    overrides: dict[str, Thresholds] = {}
    for key, value in raw.items():
        if not isinstance(value, dict):
            raise ConfigError(f"overrides.{key} must be a table")
        overrides[str(key)] = Thresholds(
            warning=_num(value.get("warning_percent"), warning, f"overrides.{key}.warning_percent"),
            critical=_num(value.get("critical_percent"), critical, f"overrides.{key}.critical_percent"),
        )
    return overrides


def load_config(
    path: str | Path | None = None,
    *,
    require_exists: bool = True,
) -> Config:
    config_path = resolve_config_path(path)
    if config_path is None:
        base_dir = Path.cwd()
        cfg = Config(
            path=None,
            base_dir=base_dir,
            inventory=base_dir / "hosts.txt",
            state_file=base_dir / "state.json",
            log_file=base_dir / "lvmon.log",
        )
        cfg.hosts = load_inventory(cfg.inventory, cfg.include_local)
        return cfg

    if not config_path.is_file():
        if require_exists:
            raise ConfigError(f"config file not found: {config_path}")
        data: dict = {}
    else:
        try:
            with config_path.open("rb") as handle:
                data = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{config_path}: invalid TOML: {exc}") from exc

    base_dir = config_path.parent
    monitor = _table(data, "monitor")
    web = _table(data, "web")
    ssh = _table(data, "ssh")
    email = _table(data, "email")
    webhook = _table(data, "webhook")

    warning = _num(monitor.get("warning_percent"), 80.0, "monitor.warning_percent")
    critical = _num(monitor.get("critical_percent"), 90.0, "monitor.critical_percent")
    if critical <= warning:
        raise ConfigError("monitor.critical_percent must be greater than monitor.warning_percent")

    inventory_value = str(monitor.get("inventory", "hosts.txt"))
    state_value = str(monitor.get("state_file", "state.json"))
    log_value = str(monitor.get("log_file", "lvmon.log"))

    def resolve(value: str) -> Path:
        candidate = Path(value).expanduser()
        return candidate if candidate.is_absolute() else base_dir / candidate

    cfg = Config(
        path=config_path,
        base_dir=base_dir,
        inventory=resolve(inventory_value),
        state_file=resolve(state_value),
        log_file=resolve(log_value),
        warning=warning,
        critical=critical,
        thin_warning=_num(
            monitor.get("thin_pool_warning_percent"), warning, "monitor.thin_pool_warning_percent"
        ),
        thin_critical=_num(
            monitor.get("thin_pool_critical_percent"), critical, "monitor.thin_pool_critical_percent"
        ),
        snapshot_warning=_num(
            monitor.get("snapshot_warning_percent"), warning, "monitor.snapshot_warning_percent"
        ),
        snapshot_critical=_num(
            monitor.get("snapshot_critical_percent"), critical, "monitor.snapshot_critical_percent"
        ),
        renotify_minutes=_int(monitor.get("renotify_minutes"), 360, "monitor.renotify_minutes"),
        alert_on_missing=_bool(monitor.get("alert_on_missing"), True),
        include_local=_bool(monitor.get("include_local"), True),
        include_non_lvm=_bool(monitor.get("include_non_lvm"), False),
        parallel=max(1, _int(monitor.get("parallel"), 8, "monitor.parallel")),
        command_timeout=max(1, _int(monitor.get("command_timeout"), 30, "monitor.command_timeout")),
        connect_timeout=max(1, _int(monitor.get("connect_timeout"), 10, "monitor.connect_timeout")),
        history_size=max(10, _int(monitor.get("history_size"), 200, "monitor.history_size")),
        lock_timeout=max(
            0.0, _num(monitor.get("lock_timeout"), 10.0, "monitor.lock_timeout")
        ),
        notify_workers=max(
            1, _int(monitor.get("notify_workers"), 4, "monitor.notify_workers")
        ),
        ssh_extra_options=_string_list(ssh.get("extra_options")),
        ssh_multiplex=_bool(ssh.get("multiplex"), False),
        ssh_control_persist=max(
            0, _int(ssh.get("control_persist"), 60, "ssh.control_persist")
        ),
        overrides=_load_overrides(_table(data, "overrides"), warning, critical),
        web_host=str(web.get("host", "127.0.0.1")),
        web_port=_int(web.get("port"), 8787, "web.port"),
        web_interval=max(0, _int(web.get("interval"), 0, "web.interval")),
        web_refresh_seconds=max(
            1, _int(web.get("refresh_seconds"), 30, "web.refresh_seconds")
        ),
        web_min_check_interval=max(
            0, _int(web.get("min_check_interval"), 10, "web.min_check_interval")
        ),
    )

    cfg.email = EmailConfig(
        enabled=_bool(email.get("enabled"), False),
        host=str(email.get("host", "")),
        port=_int(email.get("port"), 587, "email.port"),
        starttls=_bool(email.get("starttls"), True),
        ssl=_bool(email.get("ssl"), False),
        sender=str(email.get("from", "")),
        recipients=_string_list(email.get("to")),
        username=str(email.get("username", "")),
        password=str(email.get("password", "")),
        password_env=str(email.get("password_env", "LVMON_SMTP_PASSWORD")),
        timeout=max(1, _int(email.get("timeout"), 15, "email.timeout")),
        retries=max(0, _int(email.get("retries"), 1, "email.retries")),
        retry_backoff=max(
            0.0, _num(email.get("retry_backoff"), 1.0, "email.retry_backoff")
        ),
    )

    headers = webhook.get("headers", {})
    cfg.webhook = WebhookConfig(
        enabled=_bool(webhook.get("enabled"), False),
        url=str(webhook.get("url", "")),
        format=str(webhook.get("format", "generic")).lower(),
        timeout=max(1, _int(webhook.get("timeout"), 10, "webhook.timeout")),
        retries=max(0, _int(webhook.get("retries"), 2, "webhook.retries")),
        retry_backoff=max(
            0.0, _num(webhook.get("retry_backoff"), 0.5, "webhook.retry_backoff")
        ),
        headers={str(k): str(v) for k, v in headers.items()} if isinstance(headers, dict) else {},
    )
    if cfg.webhook.enabled and not cfg.webhook.url:
        raise ConfigError("webhook.enabled is true but webhook.url is empty")
    if cfg.webhook.format not in {"generic", "slack", "discord", "ntfy"}:
        raise ConfigError("webhook.format must be one of: generic, slack, discord, ntfy")
    if cfg.email.enabled and (not cfg.email.host or not cfg.email.sender or not cfg.email.recipients):
        raise ConfigError(
            "email.enabled requires email.host, email.from and at least one email.to recipient"
        )

    cfg.hosts = load_inventory(cfg.inventory, cfg.include_local)
    return cfg
