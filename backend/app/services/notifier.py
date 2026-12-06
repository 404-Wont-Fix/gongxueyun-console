"""Optional push notifications.

All channels are best-effort: a failed notification must never turn a successful
clock-in into a failure. Payloads contain no tokens, no registration numbers and
no request bodies.
"""

from __future__ import annotations

import logging
import smtplib
from email.header import Header
from email.mime.text import MIMEText
from typing import Any

import requests

from ..settings import get_settings

logger = logging.getLogger(__name__)

_TIMEOUT = 8


def channels_for(account_notify: dict[str, Any] | None) -> dict[str, str]:
    settings = get_settings()
    merged = dict(settings.notify)
    for key, value in (account_notify or {}).items():
        if value:
            merged[key] = str(value)
    return merged


def enabled_events(channels: dict[str, str]) -> set[str]:
    raw = channels.get("events") or ""
    return {item.strip() for item in raw.split(",") if item.strip()}


def notify(
    title: str,
    body: str,
    *,
    event: str,
    account_notify: dict[str, Any] | None = None,
) -> list[str]:
    channels = channels_for(account_notify)
    if event not in enabled_events(channels):
        return []
    sent: list[str] = []
    text = f"{title}\n{body}"

    webhook = channels.get("webhook")
    if webhook:
        try:
            requests.post(webhook, json={"title": title, "content": body, "event": event}, timeout=_TIMEOUT)
            sent.append("webhook")
        except requests.RequestException as exc:
            logger.warning("webhook notification failed: %s", type(exc).__name__)

    pushplus = channels.get("pushplus")
    if pushplus:
        try:
            requests.post(
                "https://www.pushplus.plus/send",
                json={"token": pushplus, "title": title, "content": body, "template": "txt"},
                timeout=_TIMEOUT,
            )
            sent.append("pushplus")
        except requests.RequestException as exc:
            logger.warning("pushplus notification failed: %s", type(exc).__name__)

    serverchan = channels.get("serverchan")
    if serverchan:
        try:
            requests.post(
                f"https://sctapi.ftqq.com/{serverchan}.send",
                data={"title": title, "desp": body},
                timeout=_TIMEOUT,
            )
            sent.append("serverchan")
        except requests.RequestException as exc:
            logger.warning("serverchan notification failed: %s", type(exc).__name__)

    ntfy = channels.get("ntfy")
    if ntfy:
        try:
            requests.post(ntfy, data=text.encode("utf-8"), timeout=_TIMEOUT)
            sent.append("ntfy")
        except requests.RequestException as exc:
            logger.warning("ntfy notification failed: %s", type(exc).__name__)

    if _send_email(channels, title, body):
        sent.append("email")

    return sent


def _send_email(channels: dict[str, str], title: str, body: str) -> bool:
    """SMTP notification (lele-compatible env names, see settings.notify).

    465 uses implicit TLS, any other port tries STARTTLS — matching the
    upstream behaviour so Gmail/QQ/163 all work with their documented ports.
    """
    user = (channels.get("smtp_user") or "").strip()
    password = (channels.get("smtp_password") or "").strip()
    recipient = (channels.get("smtp_recipient") or user).strip()
    server = (channels.get("smtp_server") or "smtp.gmail.com").strip()
    try:
        port = int(channels.get("smtp_port") or 465)
    except ValueError:
        port = 465
    if not (user and password and recipient):
        return False
    try:
        message = MIMEText(body, "plain", "utf-8")
        message["From"] = Header(user, "utf-8")
        message["To"] = Header(recipient, "utf-8")
        message["Subject"] = Header(title, "utf-8")
        if port == 465:
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(server, port, timeout=_TIMEOUT)
        else:
            smtp = smtplib.SMTP(server, port, timeout=_TIMEOUT)
            smtp.starttls()
        try:
            smtp.login(user, password)
            smtp.sendmail(user, [recipient], message.as_string())
        finally:
            smtp.quit()
        return True
    except (smtplib.SMTPException, OSError) as exc:
        logger.warning("email notification failed: %s", type(exc).__name__)
        return False
