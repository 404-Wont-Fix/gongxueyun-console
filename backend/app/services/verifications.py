"""Verification sessions: paused clock-ins that need a human step.

Lifecycle::

    captcha_required ──(points)──> retry ──> success / verification_required
    awaiting_verification (304 account risk)
        ──(user confirms, queryAxdj ok)──> resume once ──> record_confirmed
    awaiting_verification (303 face)
        ──(user confirms, record still missing)──> resend original body once
                                                   ──> record_confirmed

Rules that protect the account:

* the original request body is stored encrypted and never returned by the API;
* the continuation write is claimed in the database **before** it is sent;
* ``queryAxdj`` returning 200 means "verification acknowledged", never "attendance
  exists" — the attendance row is queried separately;
* a record-query failure never triggers a resend.
"""

from __future__ import annotations

import base64
import datetime as dt
import io
import logging
import time
import uuid
from typing import Any
from urllib.parse import quote

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from ..gxy.errors import GxyError
from ..models import Account, Execution, VerificationSession, utcnow
from ..security import decrypt_secret
from ..settings import get_settings
from . import clockin, runtime
from .github_notify import close_issue, comment_issue
from .notifier import notify

logger = logging.getLogger(__name__)

TERMINAL = {"record_confirmed", "cancelled", "expired", "failed", "superseded", "submitted_unconfirmed"}

# 已结束的验证任务在列表里保留多久：它们不该“用完就消失”，
# 操作者需要能看到刚才那次到底是被确认、被取消还是超时了。
CLOSED_RETENTION_SECONDS = 24 * 3600

# 304 核验单（outRegisterNo）服务端约 5 分钟过期；提前 60 秒续期，
# 续期后把新链接评论到原 Issue，避免用户点到旧链接（lele 同款策略）。
REGISTER_RENEW_AFTER_SECONDS = 240


def _account(db: Session, session_obj: VerificationSession) -> Account:
    account = db.get(Account, session_obj.account_id)
    if account is None:
        raise ValueError("账号已被删除")
    return account


def _close_execution(
    db: Session,
    session_obj: VerificationSession,
    account: Account,
    *,
    status: str,
    message: str,
) -> None:
    """Mirror the verification outcome onto the execution log.

    Without this the execution stays “待验证” forever even after the record was
    confirmed — which reads as “验证通过了却没有验证通过的记录”。
    """
    if not session_obj.execution_id:
        return
    execution = db.get(Execution, session_obj.execution_id)
    if execution is None:
        return
    if execution.status != status:
        execution.status = status
        execution.message = str(message)[:500]
        db.add(execution)
    if status == clockin.SUCCESS:
        clockin._mark_guard(db, execution, account, session_obj.target_date, session_obj.kind)


def _expected_attendance_id(session_obj: VerificationSession) -> str:
    """The ``attendanceId`` this attempt's save response handed back, if any."""
    data = clockin.load_payload(session_obj).get("response_data")
    return str(data.get("attendanceId") or "") if isinstance(data, dict) else ""


def _attempt_boundary(session_obj: VerificationSession) -> str:
    """Beijing-local stamp of the attempt, used to reject older records."""
    created = session_obj.created_at
    if created is None:
        return ""
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt.timezone.utc)
    return created.astimezone(get_settings().tz).strftime("%Y-%m-%d %H:%M:%S")


def browser_link(register_url: str) -> str:
    return f"https://ds.alipay.com/?scheme={quote(register_url, safe='')}"


def link_qr(register_url: str) -> str:
    """Data URL of a scannable QR encoding the deep link (best effort).

    Phones open ``alipays://`` straight into Alipay, which is the reliable way
    to start the verification from a desktop session (WeChat and desktop
    browsers refuse to hand the custom scheme over). Generated locally so the
    link never goes to a third-party QR service.
    """
    if not register_url:
        return ""
    try:
        import qrcode
    except Exception:  # noqa: BLE001 - QR is an optional convenience
        logger.info("qrcode package missing; verification QR disabled")
        return ""
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=6, border=2)
    qr.add_data(register_url)
    qr.make(fit=True)
    buffer = io.BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def public_view(db: Session, session_obj: VerificationSession) -> dict[str, Any]:
    account = db.get(Account, session_obj.account_id)
    expired = time.time() >= session_obj.expires_at and session_obj.state not in TERMINAL
    snapshot = clockin.load_payload(session_obj) if session_obj.payload_enc else {}
    link = ""
    if session_obj.register_url_enc:
        try:
            link = clockin.safe_alipay_url(decrypt_secret(session_obj.register_url_enc))
        except ValueError:
            link = ""
    state = "expired" if expired else session_obj.state
    return {
        "id": session_obj.id,
        "account_id": session_obj.account_id,
        "account_label": (account.label if account else "") or (account.phone if account else ""),
        "kind": session_obj.kind,
        "target_date": session_obj.target_date,
        "verification_type": session_obj.verification_type,
        "state": state,
        "verification_confirmed": session_obj.verification_confirmed,
        "record_confirmed": session_obj.record_confirmed,
        "resume_attempted": session_obj.resume_attempted,
        "resume_state": session_obj.resume_state,
        "attempts": session_obj.attempts,
        "server_time": session_obj.server_time,
        "created_at": session_obj.created_at.isoformat() if session_obj.created_at else None,
        "expires_at": session_obj.expires_at,
        "last_checked_at": session_obj.last_checked_at,
        "has_link": bool(link),
        "link": link,
        "browser_link": browser_link(link) if link else "",
        "link_qr": link_qr(link) if link else "",
        "is_open": state not in TERMINAL,
        "captcha": clockin.public_captcha(snapshot) if session_obj.state == "captcha_required" else None,
        "note": snapshot.get("reason") or "",
        "can_resume": (
            session_obj.state == "awaiting_verification"
            and not session_obj.resume_attempted
            and time.time() < session_obj.expires_at
        ),
    }


def list_sessions(db: Session, *, account_ids: list[int], include_closed: bool = False) -> list[dict[str, Any]]:
    if not account_ids:
        return []
    stmt = select(VerificationSession).where(VerificationSession.account_id.in_(account_ids))
    if not include_closed:
        # 已结束的任务再留 24 小时，方便回看“刚才那次到底怎么了”；
        # 只把真正的历史行过滤掉，而不是用完就从列表里消失。
        cutoff = time.time() - CLOSED_RETENTION_SECONDS
        stmt = stmt.where(
            or_(
                VerificationSession.state.not_in(list(TERMINAL)),
                VerificationSession.expires_at > cutoff,
            )
        )
    stmt = stmt.order_by(VerificationSession.created_at.desc()).limit(100)
    return [public_view(db, row) for row in db.scalars(stmt)]


def get(db: Session, session_id: str, *, account_ids: list[int]) -> VerificationSession:
    row = db.get(VerificationSession, session_id)
    if row is None or row.account_id not in account_ids:
        raise LookupError("验证任务不存在")
    return row


def _expire_if_needed(db: Session, session_obj: VerificationSession) -> None:
    if time.time() >= session_obj.expires_at and session_obj.state not in TERMINAL:
        account = db.get(Account, session_obj.account_id)
        session_obj.state = "expired"
        session_obj.payload_enc = ""
        session_obj.register_url_enc = ""
        session_obj.out_register_no_enc = ""
        db.add(session_obj)
        if account is not None:
            _close_execution(
                db,
                session_obj,
                account,
                status="expired",
                message=f"{session_obj.target_date} {session_obj.kind} 验证超时，未完成本人验证",
            )
        db.commit()
        _finish_issue(db, session_obj, "⌛ 30 分钟内未完成验证，本次任务已结束。")


def _finish_issue(db: Session, session_obj: VerificationSession, comment: str) -> None:
    """Close the paired GitHub Issue with a receipt (best effort)."""
    if not session_obj.issue_number:
        return
    try:
        close_issue(session_obj.issue_number, comment)
    except Exception as exc:  # noqa: BLE001 - notification must never break flow
        logger.info("github issue close skipped: %s", type(exc).__name__)
    session_obj.issue_number = 0
    session_obj.updated_at = utcnow()
    db.add(session_obj)
    db.commit()


def _renew_register_no(
    db: Session, session_obj: VerificationSession, account: Account
) -> bool:
    """Re-create the 304 registration before the old ticket expires.

    The platform invalidates ``outRegisterNo`` roughly every five minutes; the
    polling loop re-issues it and pushes the fresh link to the same Issue so
    the person always taps a live link. Returns True when a new ticket was
    stored.
    """
    if session_obj.verification_type != "account":
        return False
    if not session_obj.out_register_no_enc or session_obj.verification_confirmed:
        return False
    if session_obj.register_created_at <= 0:
        # Legacy row without a stamp: adopt now, renew on the next pass.
        session_obj.register_created_at = time.time()
        db.add(session_obj)
        db.commit()
        return False
    age = time.time() - session_obj.register_created_at
    if age < REGISTER_RENEW_AFTER_SECONDS:
        return False
    if time.time() >= session_obj.expires_at - 30:
        return False  # session itself is about to expire; no point renewing
    try:
        client = runtime.build_client(account)
        runtime.ensure_login(db, account, client)
        data = client.create_alipay_registration()
    except Exception as exc:  # noqa: BLE001 - renewal is best effort
        logger.info("register renewal failed for account %s: %s", account.id, type(exc).__name__)
        return False
    link = clockin.safe_alipay_url(data.get("registerUrl"))
    number = str(data.get("outRegisterNo") or "").strip()
    if not link or not clockin.REGISTER_NO_RE.fullmatch(number):
        logger.info("register renewal rejected for account %s: unusable response", account.id)
        return False
    from ..security import encrypt_secret

    session_obj.register_url_enc = encrypt_secret(link)
    session_obj.out_register_no_enc = encrypt_secret(number)
    session_obj.register_created_at = time.time()
    session_obj.updated_at = utcnow()
    db.add(session_obj)
    db.commit()
    logger.info("register renewed for session %s", session_obj.id)

    jump = clockin._jump_url(link)
    notify(
        f"工学云 {account.label or account.phone} 验证链接已续期",
        f"{session_obj.target_date} {session_obj.kind} 的验证单号已自动刷新，请用最新链接完成刷脸：\n{link}"
        + (f"\n微信中转页：{jump}" if jump else ""),
        event="verification_required",
        account_notify=account.notify,
    )
    if session_obj.issue_number:
        try:
            comment_issue(
                session_obj.issue_number,
                f"🔄 验证单号已过期，云端已自动续期，请用最新链接完成人脸核验：\n```text\n{link}\n```"
                + (f"\n中转页：{jump}" if jump else ""),
            )
        except Exception as exc:  # noqa: BLE001
            logger.info("github issue renew comment skipped: %s", type(exc).__name__)
    return True


def check(db: Session, session_obj: VerificationSession) -> dict[str, Any]:
    """Read-only poll: verification status + attendance record. Never writes attendance."""
    _expire_if_needed(db, session_obj)
    account = _account(db, session_obj)
    client = runtime.build_client(account)
    try:
        runtime.ensure_login(db, account, client)
    except Exception as exc:
        raise ValueError(f"登录已失效：{runtime.safe_error_message(exc)}") from exc

    if session_obj.verification_type == "account" and session_obj.out_register_no_enc:
        if not session_obj.verification_confirmed:
            # Ticket expiring mid-wait: re-issue it so the tapped link stays live.
            _renew_register_no(db, session_obj, account)
            try:
                registration = decrypt_secret(session_obj.out_register_no_enc)
                response = client.query_alipay_registration(registration)
                # 自动轮询只信“明确返回 true”的结果；200 + null 只说明查到了，
                # 不代表本人已经完成验证，不能据此自己往下走。
                session_obj.verification_confirmed = clockin.query_confirmed(response)
            except (GxyError, ValueError) as exc:
                logger.info("queryAxdj failed: %s", type(exc).__name__)

    expect_id = _expected_attendance_id(session_obj)
    confirmed, server_time, state = clockin.confirm_record(
        db,
        account,
        client,
        session_obj.target_date,
        session_obj.kind,
        attempts=1,
        expect_id=expect_id or None,
        # 有 attendanceId 就只认那一条；没有就只是“看一眼有没有同名卡”，
        # 据此给操作者提示，但绝不自动关单。
        not_before=None,
    )
    if server_time:
        session_obj.server_time = server_time
    if confirmed and not expect_id:
        # 没有 attendanceId 就无法证明这条记录属于本次打卡（可能是更早的同名卡）；
        # 自动轮询不关单，留给本人点「我已完成验证」。
        confirmed = False
        session_obj.resume_state = "record_seen_unconfirmed"
    session_obj.last_checked_at = time.time()
    session_obj.updated_at = utcnow()
    if confirmed:
        return _mark_confirmed(db, session_obj, account, server_time)
    if state == "query_failed":
        session_obj.resume_state = "record_query_failed"
    db.add(session_obj)
    db.commit()
    return public_view(db, session_obj)


def resume(db: Session, session_obj: VerificationSession, *, trigger: str = "manual") -> dict[str, Any]:
    """Verify (or record-check) → claim → send once → re-query. Never loops."""
    _expire_if_needed(db, session_obj)
    if session_obj.state in TERMINAL:
        return {"status": "terminal", "view": public_view(db, session_obj)}
    if session_obj.verification_type == "captcha":
        raise ValueError("该任务需要先完成点选验证码")
    if session_obj.resume_attempted:
        return {"status": "already_attempted", "view": public_view(db, session_obj)}

    account = _account(db, session_obj)
    owner = uuid.uuid4().hex
    if not runtime.acquire_lock(db, account.id, owner, get_settings().task_lock_seconds):
        return {"status": "busy", "message": "该账号正在执行其他任务，请稍后再试",
                "view": public_view(db, session_obj)}
    try:
        client = runtime.build_client(account)
        try:
            runtime.ensure_login(db, account, client)
        except Exception as exc:
            raise ValueError(f"登录已失效：{runtime.safe_error_message(exc)}") from exc

        # 1) 304: only continue when the official side acknowledged the verification.
        if session_obj.verification_type == "account":
            if session_obj.out_register_no_enc:
                try:
                    registration = decrypt_secret(session_obj.out_register_no_enc)
                    response = client.query_alipay_registration(registration)
                except GxyError as exc:
                    raise ValueError(f"查询安全验证状态失败：{runtime.safe_error_message(exc)}") from exc
                except ValueError as exc:
                    raise ValueError(str(exc)) from exc
                if clockin.query_succeeded(response):
                    session_obj.verification_confirmed = True
            session_obj.last_checked_at = time.time()
            db.add(session_obj)
            db.commit()
            if not session_obj.verification_confirmed:
                return {"status": "verification_not_confirmed", "view": public_view(db, session_obj)}

        # 2) Maybe the first request already landed (verification completed late).
        confirmed, server_time, state = clockin.confirm_record(
            db,
            account,
            client,
            session_obj.target_date,
            session_obj.kind,
            attempts=2,
            delay=1.0,
            expect_id=_expected_attendance_id(session_obj) or None,
            not_before=_attempt_boundary(session_obj),
        )
        if confirmed:
            return {"status": "record_confirmed", "view": _mark_confirmed(db, session_obj, account, server_time)}
        if state == "query_failed" and session_obj.verification_type == "face":
            # For a face retry we will not send blind when we cannot read records.
            return {"status": "record_query_failed",
                    "message": "考勤记录查询失败，未重提；请稍后先检查记录",
                    "view": public_view(db, session_obj)}

        # 3) Claim the single continuation, then send it.
        claimed = db.execute(
            update(VerificationSession)
            .where(VerificationSession.id == session_obj.id, VerificationSession.resume_attempted.is_(False))
            .values(resume_attempted=True, resume_state="sending", updated_at=utcnow())
            .execution_options(synchronize_session=False)
        ).rowcount
        db.commit()
        db.refresh(session_obj)
        if not claimed:
            return {"status": "already_attempted", "view": public_view(db, session_obj)}

        snapshot = clockin.load_payload(session_obj)
        body = dict(snapshot.get("body") or {})
        if not body:
            session_obj.state = "failed"
            session_obj.resume_state = "context_missing"
            db.add(session_obj)
            _close_execution(db, session_obj, account, status="failed", message="验证后续提失败：原请求上下文缺失")
            db.commit()
            return {"status": "context_missing", "view": public_view(db, session_obj)}

        if session_obj.verification_type == "account":
            registration = ""
            if session_obj.out_register_no_enc:
                registration = decrypt_secret(session_obj.out_register_no_enc)
            if registration:
                body["outRegisterNo"] = registration
            if isinstance(snapshot.get("response_data"), dict) and snapshot["response_data"].get("attendanceId"):
                body["attendanceId"] = snapshot["response_data"]["attendanceId"]

        replace = bool(snapshot.get("replace"))
        try:
            response = client.save_attendance(
                body, replace=replace, teacher=(client.session.user_type or "").lower() == "teacher"
            )
        except GxyError as exc:
            session_obj.resume_state = "uncertain"
            db.add(session_obj)
            _close_execution(
                db,
                session_obj,
                account,
                status="submitted_unconfirmed",
                message=f"{session_obj.target_date} {session_obj.kind} 续提结果未知，请核对考勤记录",
            )
            db.commit()
            return {
                "status": "uncertain",
                "message": f"续提结果未知（{runtime.safe_error_message(exc)}），请先检查考勤记录",
                "view": public_view(db, session_obj),
            }

        if response.marker in {"302", "303", "304"}:
            session_obj.resume_state = "verification_required_again"
            session_obj.state = "awaiting_verification"
            session_obj.updated_at = utcnow()
            db.add(session_obj)
            db.commit()
            return {"status": "verification_required_again", "view": public_view(db, session_obj)}

        confirmed, server_time, state = clockin.confirm_record(
            db,
            account,
            client,
            session_obj.target_date,
            session_obj.kind,
            attempts=3,
            delay=1.5,
            expect_id=clockin.attendance_id_of(response) or None,
            not_before=_attempt_boundary(session_obj),
        )
        session_obj.last_checked_at = time.time()
        if confirmed:
            return {"status": "record_confirmed", "view": _mark_confirmed(db, session_obj, account, server_time)}
        session_obj.resume_state = "submitted_unconfirmed" if response.ok else "rejected"
        session_obj.state = "submitted_unconfirmed" if response.ok else "failed"
        db.add(session_obj)
        _close_execution(
            db,
            session_obj,
            account,
            status="submitted_unconfirmed" if response.ok else "rejected",
            message=(
                f"{session_obj.target_date} {session_obj.kind} 已续提，等待记录确认"
                if response.ok
                else f"{session_obj.target_date} {session_obj.kind} 续提被拒绝：code={response.code}"
            ),
        )
        db.commit()
        return {
            "status": session_obj.resume_state,
            "message": "" if response.ok else f"续提被拒绝：code={response.code} msg={response.msg}",
            "view": public_view(db, session_obj),
        }
    finally:
        runtime.release_lock(db, account.id, owner)


def _mark_confirmed(
    db: Session, session_obj: VerificationSession, account: Account, server_time: str
) -> dict[str, Any]:
    session_obj.state = "record_confirmed"
    session_obj.record_confirmed = True
    session_obj.verification_confirmed = True
    session_obj.resume_state = "confirmed"
    session_obj.server_time = server_time
    session_obj.payload_enc = ""
    session_obj.register_url_enc = ""
    session_obj.out_register_no_enc = ""
    db.add(session_obj)
    account.last_status = clockin.SUCCESS
    account.last_message = f"{session_obj.target_date} {session_obj.kind} 已确认"
    db.add(account)
    _close_execution(
        db,
        session_obj,
        account,
        status=clockin.SUCCESS,
        message=f"{session_obj.target_date} {session_obj.kind} 验证通过，已由服务端记录确认",
    )
    db.commit()
    _finish_issue(db, session_obj, f"✅ {session_obj.target_date} {session_obj.kind} 打卡已确认，任务关闭。")
    notify(
        f"工学云 {account.label or account.phone} 打卡已确认",
        f"{session_obj.target_date} {session_obj.kind} 已由服务端记录确认。",
        event="daily_summary",
        account_notify=account.notify,
    )
    return public_view(db, session_obj)


def dismiss(db: Session, session_obj: VerificationSession) -> dict[str, Any]:
    if session_obj.record_confirmed:
        raise ValueError("已确认的记录不能取消")
    account = _account(db, session_obj)
    session_obj.state = "cancelled"
    session_obj.payload_enc = ""
    session_obj.register_url_enc = ""
    session_obj.out_register_no_enc = ""
    db.add(session_obj)
    _close_execution(
        db,
        session_obj,
        account,
        status="cancelled",
        message=f"{session_obj.target_date} {session_obj.kind} 验证任务已取消（不影响官方记录）",
    )
    db.commit()
    _finish_issue(db, session_obj, "❌ 任务已被操作者取消，关闭本 Issue。")
    return public_view(db, session_obj)


def auto_resume_due(db: Session, *, limit: int = 20) -> int:
    """Scheduler hook: continue account sessions whose verification is confirmed.

    Only sessions where the *server explicitly* confirmed the verification are
    continued. ``200 + null`` from ``queryAxdj`` is not enough: that would let
    the scheduler spend the single continuation before the person verified.
    """
    now = time.time()
    rows = db.scalars(
        select(VerificationSession)
        .where(VerificationSession.state == "awaiting_verification")
        .where(VerificationSession.expires_at > now)
        .where(VerificationSession.resume_attempted.is_(False))
        .where(VerificationSession.verification_type == "account")
        .where(VerificationSession.out_register_no_enc != "")
        .where(VerificationSession.verification_confirmed.is_(True))
        .order_by(VerificationSession.created_at)
        .limit(limit)
    ).all()
    done = 0
    for row in rows:
        try:
            result = resume(db, row, trigger="auto")
            if result["status"] in {"record_confirmed", "submitted_unconfirmed", "verification_required_again"}:
                done += 1
        except Exception as exc:  # noqa: BLE001 - one broken session must not stop the scan
            logger.warning("auto resume failed for %s: %s", row.id, type(exc).__name__)
            db.rollback()
    return done


def poll_active_sessions(db: Session, *, limit: int = 20) -> int:
    """Refresh state for sessions still awaiting verification (read-only)."""
    now = time.time()
    rows = db.scalars(
        select(VerificationSession)
        .where(VerificationSession.state == "awaiting_verification")
        .where(VerificationSession.expires_at > now)
        .where(now - VerificationSession.last_checked_at > 8)
        .order_by(VerificationSession.created_at)
        .limit(limit)
    ).all()
    for row in rows:
        try:
            check(db, row)
        except Exception as exc:  # noqa: BLE001
            logger.info("session poll skipped for %s: %s", row.id, type(exc).__name__)
            db.rollback()
    return len(rows)
