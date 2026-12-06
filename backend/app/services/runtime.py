"""Per-account runtime: build a client, log in, refresh plan, record executions."""

from __future__ import annotations

import json
import logging
import datetime as dt
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from ..gxy.client import GxyClient, GxyResponse, SessionState
from ..gxy.captcha import CaptchaSolver
from ..gxy.errors import GxyAuthError, GxyError
from ..gxy.models import LoginUser, PlanSummary, pick_plan
from ..models import Account, Execution, utcnow
from ..security import decrypt_secret, encrypt_secret
from ..settings import get_settings

logger = logging.getLogger(__name__)


class LoginRequired(GxyError):
    """The stored session is unusable and the caller must log in first."""


@dataclass
class ExecutionResult:
    execution: Execution
    response: GxyResponse | None = None


def device_state(account: Account) -> str:
    return str((account.device or {}).get("state") or "mobile")


LOGIN_MODES = ("android", "web", "token")


def login_mode(account: Account) -> str:
    """Which credential channel this account uses: android / web / token."""
    mode = str(getattr(account, "login_mode", "") or "android").strip().lower()
    return mode if mode in LOGIN_MODES else "android"


def device_brand(account: Account) -> str:
    return str((account.device or {}).get("brand") or "Android")


def device_system_version(account: Account) -> str:
    return str((account.device or {}).get("systemVersion") or "13")


def build_client(account: Account) -> GxyClient:
    settings = get_settings()
    stored = None
    if account.session_enc:
        try:
            stored = json.loads(decrypt_secret(account.session_enc))
        except ValueError:
            logger.warning("account %s session cannot be decrypted; will re-login", account.id)
            stored = None
    return GxyClient(
        session=SessionState.from_store(stored),
        captcha=CaptchaSolver.from_settings(settings.captcha_model_dir),
        timeout=settings.gxy_timeout_seconds,
        package_version=settings.gxy_package_version,
        build_number=settings.gxy_build_number,
        code_version=settings.gxy_code_version,
        http=_proxied_session(),
    )


def _proxied_session():
    """A fresh requests.Session with the resolved proxy attached (if any).

    Only the gxy client session carries a proxy — notifications, calendars and
    GitHub stay direct, so credentials never leak into the environment.
    """
    import requests

    from . import proxy

    session = requests.Session()
    proxy.apply_to(session)
    return session


def persist_session(db: Session, account: Account, client: GxyClient) -> None:
    account.session_enc = encrypt_secret(json.dumps(client.session.to_store(), ensure_ascii=False))
    account.session_updated_at = utcnow()
    db.add(account)


def login_account(db: Session, account: Account, client: GxyClient) -> LoginUser:
    mode = login_mode(account)
    if mode == "token":
        # 手工 token 模式：永不调用登录接口，避免挤掉手机端会话。
        return apply_manual_session(db, account, client)
    password = decrypt_secret(account.password_enc)
    user, _ = client.login(
        account.phone,
        password,
        system=device_brand(account),
        system_version=device_system_version(account),
        login_type=mode,
    )
    persist_session(db, account, client)
    account.last_status = "logged_in"
    account.last_message = "登录成功"
    db.add(account)
    db.commit()
    return user


def apply_manual_session(db: Session, account: Account, client: GxyClient) -> LoginUser:
    """Token 模式：把手工粘贴的会话装进客户端，绝不调用登录接口。

    token 失效时不自动重登，只把问题抛回给操作者（去换 token），
    这正是 keepLogin 类项目的做法。
    """
    if not account.manual_session_enc:
        raise LoginRequired("Token 模式下没有可用 token，请在账号设置里粘贴 token")
    try:
        stored = json.loads(decrypt_secret(account.manual_session_enc))
    except ValueError as exc:
        raise LoginRequired("保存的 token 无法解密，请重新粘贴 token") from exc
    client.session = SessionState.from_store(stored)
    if not client.session.ready:
        raise LoginRequired("token 信息不完整（缺 token / userId），请重新粘贴")
    persist_session(db, account, client)
    return LoginUser(
        user_id=client.session.user_id,
        token=client.session.token,
        role_key=client.session.role_key,
        user_type=client.session.user_type,
    )


def ensure_login(db: Session, account: Account, client: GxyClient) -> LoginUser:
    if client.session.ready:
        if _session_soft_expired(account) and login_mode(account) != "token":
            # 12h 软 TTL 主动续签（lele SESSION_CACHE_TTL 同款）：在写任务前
            # 刷新凭证，避免 401 中途熔断。续签失败则沿用现有会话，绝不
            # 因为主动续签把本来能用的会话弄挂。
            try:
                return login_account(db, account, client)
            except Exception as exc:  # noqa: BLE001 - soft refresh is opportunistic
                logger.info(
                    "session soft-TTL refresh failed for account %s, reusing cached: %s",
                    account.id, type(exc).__name__,
                )
        return LoginUser(
            user_id=client.session.user_id,
            token=client.session.token,
            role_key=client.session.role_key,
            user_type=client.session.user_type,
        )
    return login_account(db, account, client)


def _session_soft_expired(account: Account) -> bool:
    ttl = get_settings().session_soft_ttl_seconds
    if ttl <= 0 or not account.session_updated_at:
        return False
    stamp = account.session_updated_at
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=dt.timezone.utc)
    age = (dt.datetime.now(dt.timezone.utc) - stamp).total_seconds()
    return age >= ttl


def refresh_plan(db: Session, account: Account, client: GxyClient) -> PlanSummary | None:
    plan = client.fetch_plan()
    if plan:
        account.plan = dict(plan.raw)
        account.plan_updated_at = utcnow()
        db.add(account)
        db.commit()
    return plan


def cached_plan(account: Account) -> PlanSummary | None:
    return pick_plan([account.plan]) if account.plan else None


# --------------------------------------------------------------------- locks
def acquire_lock(db: Session, account_id: int, owner: str, ttl_seconds: int) -> bool:
    """Compare-and-set lock so one account never runs two writes at once."""
    now = time.time()
    result = db.execute(
        update(Account)
        .where(Account.id == account_id)
        .where(or_(Account.locked_until < now, Account.lock_owner == owner, Account.lock_owner == ""))
        .values(lock_owner=owner, locked_until=now + ttl_seconds)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return bool(result.rowcount)


def release_lock(db: Session, account_id: int, owner: str) -> None:
    db.execute(
        update(Account)
        .where(Account.id == account_id, Account.lock_owner == owner)
        .values(lock_owner="", locked_until=0.0)
        .execution_options(synchronize_session=False)
    )
    db.commit()


# ---------------------------------------------------------------- executions
def start_execution(
    db: Session,
    account: Account,
    *,
    kind: str,
    trigger: str,
    target_date: str = "",
    message: str = "",
    subtype: str = "",
) -> Execution:
    execution = Execution(
        account_id=account.id,
        kind=kind,
        subtype=subtype,
        trigger=trigger,
        status="running",
        target_date=target_date,
        message=message,
    )
    db.add(execution)
    db.commit()
    db.refresh(execution)
    return execution


def finish_execution(
    db: Session,
    execution: Execution,
    *,
    status: str,
    message: str,
    detail: dict[str, Any] | None = None,
    account: Account | None = None,
) -> Execution:
    execution.status = status
    execution.message = (message or "")[:500]
    if detail is not None:
        execution.detail = detail
    execution.finished_at = utcnow()
    started = execution.created_at
    if started is not None:
        # SQLite returns naive datetimes even for timezone=True columns.
        if started.tzinfo is None:
            started = started.replace(tzinfo=dt.timezone.utc)
        delta = (execution.finished_at - started).total_seconds()
        execution.duration_ms = max(0, int(delta * 1000))
    db.add(execution)
    if account is not None:
        account.last_status = status
        account.last_message = (message or "")[:255]
        account.last_run_at = execution.finished_at
        db.add(account)
    db.commit()
    return execution


def safe_error_message(exc: Exception) -> str:
    """Never leak tokens/ciphertext from an exception repr into logs or the UI."""
    if isinstance(exc, GxyAuthError):
        return "登录已失效，请重新登录"
    if isinstance(exc, GxyError):
        return str(exc)[:300]
    return f"{type(exc).__name__}: {str(exc)[:200]}"
