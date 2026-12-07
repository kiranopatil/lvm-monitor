"""Email and webhook delivery."""

from __future__ import annotations

import json
import smtplib
import ssl
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage

from .config import Config
from .messages import (
    format_event_message,
    format_event_title,
    format_subject,
    primary_percent,
)


def _send_email(events: list[dict], cfg: Config) -> str:
    email = cfg.email
    if len(events) == 1:
        subject = format_subject(events[0])
    else:
        counts: dict[str, int] = {}
        for event in events:
            counts[event.get("severity", "warning")] = (
                counts.get(event.get("severity", "warning"), 0) + 1
            )
        parts = ", ".join(f"{count} {name}" for name, count in sorted(counts.items()))
        subject = f"[LVMON] {len(events)} events: {parts}"

    body = "\n\n".join(format_event_message(event) for event in events)
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = email.sender
    message["To"] = ", ".join(email.recipients)
    message.set_content(body + "\n")

    try:
        context = ssl.create_default_context()
        if email.ssl:
            client = smtplib.SMTP_SSL(
                email.host, email.port, timeout=email.timeout, context=context
            )
        else:
            client = smtplib.SMTP(email.host, email.port, timeout=email.timeout)
        try:
            client.ehlo()
            if email.starttls and not email.ssl:
                client.starttls(context=context)
                client.ehlo()
            password = email.resolved_password()
            if email.username:
                client.login(email.username, password)
            client.send_message(message)
        finally:
            try:
                client.quit()
            except Exception:
                pass
    except Exception as exc:
        return f"failed: {exc}"
    return "sent"


def _webhook_payload(event: dict, cfg: Config) -> tuple[str, dict[str, str], bytes]:
    title = format_event_title(event)
    message = format_event_message(event)
    percent = primary_percent(event.get("details"))
    severity = event.get("severity", "warning")
    text = f"{title}\n\n{message}"
    headers = {
        "User-Agent": "lvmon/1.0",
        "Content-Type": "application/json",
    }
    headers.update(cfg.webhook.headers)

    if cfg.webhook.format == "slack":
        body = {"text": text}
    elif cfg.webhook.format == "discord":
        body = {"content": text[:1900]}
    elif cfg.webhook.format == "ntfy":
        priority = {"critical": "5", "warning": "4", "ok": "3"}.get(severity, "3")
        tags = {"critical": "rotating_light", "warning": "warning", "ok": "white_check_mark"}
        headers.update(
            {
                "Content-Type": "text/plain; charset=utf-8",
                "Title": title,
                "Priority": priority,
                "Tags": tags.get(severity, "information_source"),
            }
        )
        return "POST", headers, message.encode("utf-8")
    else:
        body = {
            "app": "lvmon",
            "type": event.get("type"),
            "severity": severity,
            "host": event.get("host"),
            "volume": event.get("volume"),
            "percent": percent,
            "title": title,
            "summary": event.get("summary"),
            "message": message,
            "timestamp": event.get("time"),
        }

    return "POST", headers, json.dumps(body).encode("utf-8")


def _send_webhook(event: dict, cfg: Config) -> tuple[bool, str]:
    method, headers, payload = _webhook_payload(event, cfg)
    request = urllib.request.Request(
        cfg.webhook.url, data=payload, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=cfg.webhook.timeout) as response:
            status = getattr(response, "status", 200)
            if 200 <= status < 300:
                return True, f"sent ({status})"
            return False, f"failed: HTTP {status}"
    except urllib.error.HTTPError as exc:
        return False, f"failed: HTTP {exc.code}"
    except Exception as exc:
        return False, f"failed: {exc}"


def _send_email_with_retries(events: list[dict], cfg: Config) -> str:
    attempts = cfg.email.retries + 1
    delay = cfg.email.retry_backoff
    last = "failed: not attempted"
    for attempt in range(attempts):
        last = _send_email(events, cfg)
        if last == "sent":
            return last
        if attempt + 1 < attempts and delay > 0:
            time.sleep(delay)
            delay *= 2
    return last


def _send_webhook_with_retries(event: dict, cfg: Config) -> tuple[bool, str]:
    attempts = cfg.webhook.retries + 1
    delay = cfg.webhook.retry_backoff
    last: tuple[bool, str] = (False, "failed: not attempted")
    for attempt in range(attempts):
        last = _send_webhook(event, cfg)
        if last[0]:
            return last
        if attempt + 1 < attempts and delay > 0:
            time.sleep(delay)
            delay *= 2
    return last


def deliver_events(events: list[dict], cfg: Config, logger=None) -> dict:
    """Deliver events to every enabled channel in parallel.

    Email is one message for the whole batch; webhooks are one request per
    event. A bounded worker pool keeps slow SMTP/webhook endpoints from
    blocking the collection pipeline while still limiting concurrency.
    """
    result = {"email": "disabled", "webhook": "disabled"}
    if not events:
        return result

    for event in events:
        event["delivery"] = {
            "email": "disabled" if not cfg.email.enabled else "pending",
            "webhook": "disabled" if not cfg.webhook.enabled else "pending",
        }

    with ThreadPoolExecutor(max_workers=max(1, cfg.notify_workers)) as pool:
        email_future = (
            pool.submit(_send_email_with_retries, events, cfg)
            if cfg.email.enabled
            else None
        )
        webhook_futures = {}
        if cfg.webhook.enabled:
            for event in events:
                future = pool.submit(_send_webhook_with_retries, event, cfg)
                webhook_futures[future] = event

        if email_future is not None:
            result["email"] = email_future.result()
            for event in events:
                event["delivery"]["email"] = result["email"]
            if logger and result["email"] != "sent":
                logger.error("email delivery %s", result["email"])

        for future, event in webhook_futures.items():
            ok, status = future.result()
            event["delivery"]["webhook"] = status
            result["webhook"] = status
            if logger and not ok:
                logger.error(
                    "webhook delivery %s for %s", status, format_event_title(event)
                )

    return result


def make_test_event(host: str = "demo-host", volume: str = "vg0/demo") -> dict:
    from .util import iso_now

    return {
        "time": iso_now(),
        "epoch": 0,
        "host": host,
        "target": "test",
        "volume": volume,
        "type": "alert",
        "severity": "warning",
        "previous": "ok",
        "summary": "test alert from lvmon",
        "error": None,
        "details": {
            "key": volume,
            "kind": "lv",
            "device": "/dev/mapper/vg0-demo",
            "mountpoint": "/srv/demo",
            "percent": 84.2,
            "data_percent": None,
            "metadata_percent": None,
            "fs_total": 100 * 1024**3,
            "fs_used": 84 * 1024**3,
            "fs_avail": 16 * 1024**3,
            "reasons": ["filesystem 84.2% used (test alert)"],
            "note": None,
        },
    }
