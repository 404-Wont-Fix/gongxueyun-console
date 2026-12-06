"""Outbound proxy for the 工学云 API (optional, lele-style).

Design (mirrors GongXueYunPass ``setup_proxy`` but scoped to the gxy client
session instead of mutating process-wide env vars):

* ``GXY_PROXY_API_URL`` — dynamic short-lived proxy extraction API (fetched
  fresh, because these IPs expire in minutes); formats accepted: plain
  ``ip:port`` / ``user:pass@ip:port`` text, JSON ``{"ip":..,"port":..}`` or
  ``{"data":[{"ip":..,"port":..}]}``.
* ``GXY_PROXY_URL`` — static proxy, used when the dynamic API yields nothing.
* Health probe against the real API port *before* use: a dead proxy must not
  break the run, so a failed probe degrades to direct connection and raises
  one ``failed`` notification instead of silently timing out every request.
* Resolved proxies are applied **only** to the gxy client's ``requests.Session``
  — notifications, calendars and GitHub stay direct, so no ``NO_PROXY``
  bookkeeping is needed and credentials never touch the environment.
* Proxy credentials are masked in every log line (``scheme://***@host:port``).
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import requests

from ..settings import get_settings

logger = logging.getLogger(__name__)

# Re-resolve dynamic proxies on this cadence; short-lived IPs die in minutes.
PROXY_TTL_SECONDS = 300
PROBE_TIMEOUT = 12.0

_ENDPOINT_RE = re.compile(r"(?:[^\s:@/]+(?::[^\s:@/]*)?@)?[^\s:/]+:\d{1,5}")

_lock = threading.Lock()
_state: dict[str, Any] = {"proxy": None, "resolved_at": 0.0, "warned": False}


def mask_url(url: str) -> str:
    """``http://user:pass@host:port`` → ``http://***@host:port`` (log-safe)."""
    if not url:
        return ""
    try:
        parsed = urlsplit(url)
        if parsed.username is not None or parsed.password is not None:
            host = parsed.hostname or ""
            if parsed.port:
                host = f"{host}:{parsed.port}"
            scheme = f"{parsed.scheme}://" if parsed.scheme else ""
            return f"{scheme}***@{host}"
    except ValueError:
        pass
    if "@" in url:
        sep = url.find("://")
        at = url.rfind("@")
        if sep != -1 and at > sep:
            return f"{url[:sep + 3]}***@{url[at + 1:]}"
        return f"***@{url[at + 1:]}"
    return url


def _normalize_candidate(text: str) -> str:
    """Turn one extraction-API answer into a proxy URL."""
    raw = (text or "").strip()
    if not raw:
        return ""
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except ValueError:
            return ""
        if isinstance(data, dict):
            ip = data.get("ip")
            port = data.get("port")
            if not ip and isinstance(data.get("data"), list) and data["data"]:
                first = data["data"][0]
                if isinstance(first, dict):
                    ip, port = first.get("ip"), first.get("port")
                elif isinstance(first, str):
                    raw = first
            if ip and port:
                user, password = data.get("user") or "", data.get("password") or ""
                auth = f"{user}:{password}@" if user and password else ""
                return f"http://{auth}{ip}:{port}"
    if raw.startswith("http://") or raw.startswith("https://") or raw.startswith("socks"):
        return raw
    # Plain ``host:port`` / ``user:pass@host:port`` — anything that does not
    # look like an endpoint (an HTML error page, for example) is rejected so a
    # broken extractor can never be passed to requests as a "proxy".
    if "://" not in raw and _ENDPOINT_RE.fullmatch(raw):
        return f"http://{raw}"
    return ""


def fetch_dynamic(api_url: str, *, timeout: float = 10.0) -> str:
    try:
        response = requests.get(api_url, timeout=timeout)
        response.raise_for_status()
    except requests.RequestException as exc:
        logger.info("dynamic proxy fetch failed: %s", type(exc).__name__)
        return ""
    return _normalize_candidate(response.text)


def probe(proxy_url: str) -> bool:
    """Cheap liveness check against the real API port before committing."""
    from ..gxy import constants as C  # local import: keep settings import light

    settings = get_settings()
    if not settings.gxy_proxy_probe:
        return True
    proxies = {"http": proxy_url, "https": proxy_url}
    try:
        response = requests.post(
            f"{C.BASE_URL}{C.CAPTCHA_GET}",
            json={},
            proxies=proxies,
            timeout=PROBE_TIMEOUT,
        )
        # Any HTTP answer (even 4xx/401) proves the tunnel reaches the API.
        return bool(response.status_code)
    except requests.RequestException as exc:
        logger.info("proxy probe failed (%s): %s", mask_url(proxy_url), type(exc).__name__)
        return False


def current_proxy() -> str | None:
    """Resolved working proxy, or ``None`` for direct connection.

    Cached for ``PROXY_TTL_SECONDS``; a probe failure degrades to direct and
    warns once per process instead of notifying on every clock-in.
    """
    settings = get_settings()
    static = (settings.gxy_proxy_url or "").strip()
    dynamic_api = (settings.gxy_proxy_api_url or "").strip()
    if not static and not dynamic_api:
        return None

    now = time.monotonic()
    with _lock:
        if now - float(_state["resolved_at"]) < PROXY_TTL_SECONDS:
            return _state["proxy"]  # type: ignore[return-value]

    candidate = ""
    if dynamic_api:
        candidate = fetch_dynamic(dynamic_api)
        if candidate:
            logger.info("dynamic proxy acquired: %s", mask_url(candidate))
    if not candidate and static:
        candidate = static if "://" in static else f"http://{static}"

    resolved: str | None = None
    if candidate:
        if probe(candidate):
            resolved = candidate
        else:
            logger.warning("proxy unhealthy, falling back to direct: %s", mask_url(candidate))
            _warn_fallback(candidate)

    with _lock:
        _state["proxy"] = resolved
        _state["resolved_at"] = now
        if resolved:
            _state["warned"] = False
    return resolved


def _warn_fallback(candidate: str) -> None:
    with _lock:
        if _state["warned"]:
            return
        _state["warned"] = True
    try:
        from .notifier import notify

        notify(
            "工学云代理告警",
            f"代理 {mask_url(candidate)} 无法连通工学云接口，已自动降级为直连；"
            "海外直连可能触发 304 风控，请检查代理服务。",
            event="failed",
        )
    except Exception:  # noqa: BLE001 - notification must never break the run
        logger.info("proxy fallback notification failed")


def apply_to(session: requests.Session) -> str | None:
    """Attach the resolved proxy to the gxy client session (best effort)."""
    try:
        proxy = current_proxy()
        if proxy:
            session.proxies.update({"http": proxy, "https": proxy})
        return proxy
    except Exception as exc:  # noqa: BLE001 - never break client construction
        logger.info("proxy apply skipped: %s", type(exc).__name__)
        return None


def reset_cache() -> None:
    """Tests: forget the resolved proxy."""
    with _lock:
        _state.update({"proxy": None, "resolved_at": 0.0, "warned": False})
