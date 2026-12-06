"""In-process scheduler.

Single-process by design: two schedulers on the same database would race on the
same account. If you scale the backend, run the scheduler in exactly one replica
(``SCHEDULER_ENABLED=false`` elsewhere) — the per-account lock still protects
writes, but duplicate *attempts* would waste captcha quota.
"""

from __future__ import annotations

import datetime as dt
import logging
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..db import SessionLocal
from ..models import Account, Execution, VerificationSession
from ..settings import get_settings
from . import clockin, report_pipeline, reports, verifications
from .holidays import day_schedule
from .notifier import notify

logger = logging.getLogger(__name__)

OPEN_STATES = {
    clockin.SUCCESS,
    clockin.SUBMITTED,
    clockin.VERIFICATION,
    clockin.CAPTCHA,
    "running",
}
WINDOW_MINUTES = 45


def _due(now: dt.datetime, hhmm: str, window_minutes: int = WINDOW_MINUTES) -> bool:
    try:
        hour, minute = (int(part) for part in hhmm.split(":", 1))
    except (ValueError, AttributeError):
        return False
    scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return scheduled <= now < scheduled + dt.timedelta(minutes=window_minutes)


def _weekday_ok(account: Account, day: dt.date) -> bool:
    allowed = {item.strip() for item in (account.weekdays or "").split(",") if item.strip()}
    return not allowed or str(day.isoweekday()) in allowed


CYCLE_INTERVAL_SECONDS = 1800  # how often each account's generate cycle may run


def _already_handled(db: Session, account_id: int, day: str, kind: str) -> bool:
    """True when today's kind already ran or is still running.

    A crashed process can leave a row in ``running`` forever; such a row stops
    counting after 15 minutes so the schedule can recover.
    """
    stale_before = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=15)
    stmt = (
        select(Execution.id)
        .where(Execution.account_id == account_id)
        .where(Execution.target_date == day)
        .where(Execution.subtype == kind)
        .where(Execution.status.in_(OPEN_STATES))
        .where(or_(Execution.status != "running", Execution.created_at >= stale_before))
        .limit(1)
    )
    return db.scalar(stmt) is not None


def _opposite_handled(db: Session, account_id: int, day: str, kind: str) -> bool:
    opposite = ("START", "END") if kind == "HOLIDAY" else ("HOLIDAY",)
    return any(_already_handled(db, account_id, day, other) for other in opposite)


def _open_verification(db: Session, account_id: int) -> bool:
    row = db.scalar(
        select(VerificationSession.id)
        .where(VerificationSession.account_id == account_id)
        .where(VerificationSession.state.not_in(list(verifications.TERMINAL)))
        .limit(1)
    )
    return row is not None


class AppScheduler:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.scheduler = BackgroundScheduler(timezone=self.settings.tz, daemon=True)
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="gxy-job")
        self._inflight: set[str] = set()
        self._lock = threading.Lock()
        self._last_summary_day = ""
        self._cycle_last: dict[int, float] = {}

    # ------------------------------------------------------------------ public
    def start(self) -> None:
        if not self.settings.scheduler_enabled:
            logger.info("scheduler disabled by configuration")
            return
        self.scheduler.add_job(
            self.tick,
            "interval",
            seconds=self.settings.scheduler_tick_seconds,
            id="tick",
            max_instances=1,
            coalesce=True,
            next_run_time=dt.datetime.now(self.settings.tz) + dt.timedelta(seconds=10),
        )
        self.scheduler.add_job(
            self.daily_summary,
            CronTrigger(hour=22, minute=30, timezone=self.settings.tz),
            id="summary",
            max_instances=1,
        )
        self.scheduler.start()
        logger.info("scheduler started (tick=%ss)", self.settings.scheduler_tick_seconds)

    def shutdown(self) -> None:
        try:
            self.scheduler.shutdown(wait=False)
        except Exception:  # pragma: no cover - already stopped
            pass
        self.pool.shutdown(wait=False)

    # -------------------------------------------------------------------- tick
    def tick(self) -> None:
        now = dt.datetime.now(self.settings.tz)
        day = now.date()
        try:
            with SessionLocal() as db:
                accounts = db.scalars(select(Account).where(Account.enabled.is_(True))).all()
                for account in accounts:
                    if account.auto_clock_in:
                        self._plan_clock_ins(db, account, now)
                    if account.auto_reports:
                        # Generation is decoupled from upload: keep the queue
                        # filled (idempotent, throttled), then upload when due.
                        if self._cycle_due(account.id):
                            self._submit(
                                f"cycle:{account.id}",
                                account.id,
                                lambda a=account: self._run_generation(a.id),
                            )
                        if reports.due_queue(db, account, now):
                            self._submit(
                                f"report:{account.id}",
                                account.id,
                                lambda a=account, n=now: self._run_reports(a.id, n),
                            )
                try:
                    verifications.poll_active_sessions(db)
                    verifications.auto_resume_due(db)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("verification scan failed: %s", type(exc).__name__)
        except Exception as exc:  # noqa: BLE001 - scheduler must never die
            logger.exception("scheduler tick failed: %s", type(exc).__name__)

    def _plan_clock_ins(self, db: Session, account: Account, now: dt.datetime) -> None:
        day = now.date().isoformat()
        plan = day_schedule(db, account, now.date())
        for slot in plan["slots"]:
            kind, hhmm = slot["kind"], slot["time"]
            if not _due(now, hhmm) or _opposite_handled(db, account.id, day, kind):
                continue
            if _already_handled(db, account.id, day, kind) or _open_verification(db, account.id):
                continue
            # Spread accounts inside the window instead of one burst at :00.
            delay = random.randint(0, 90)
            self._submit(f"{account.id}:{kind}", account.id, lambda a=account, k=kind, d=day: self._run_clock_in(a.id, k, d), delay)

    def _submit(self, key: str, account_id: int, fn, delay: int = 0) -> None:
        with self._lock:
            if key in self._inflight:
                return
            self._inflight.add(key)
        if self.settings.scheduler_enabled and self.scheduler.running:
            self.scheduler.add_job(
                self._wrap,
                "date",
                run_date=dt.datetime.now(self.settings.tz) + dt.timedelta(seconds=delay),
                args=[key, fn],
                id=f"job-{key}-{random.randint(0, 1 << 30)}",
                max_instances=1,
                misfire_grace_time=120,
            )
        else:  # pragma: no cover - used by tests / manual ticks
            self._wrap(key, fn)

    def _wrap(self, key: str, fn) -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            logger.warning("scheduled job %s failed: %s", key, type(exc).__name__)
        finally:
            with self._lock:
                self._inflight.discard(key)

    # ------------------------------------------------------------------- jobs
    def _run_clock_in(self, account_id: int, kind: str, target_day: str | None = None) -> None:
        with SessionLocal() as db:
            account = db.get(Account, account_id)
            if account is None or not account.enabled or not account.auto_clock_in:
                return
            now = dt.datetime.now(self.settings.tz)
            day = now.date().isoformat()
            if target_day and day != target_day:
                return
            # Re-evaluate after the delayed queue: settings / calendar may change.
            plan = day_schedule(db, account, now.date())
            if not any(s["kind"] == kind and _due(now, s["time"]) for s in plan["slots"]):
                return
            if _already_handled(db, account.id, day, kind) or _opposite_handled(db, account.id, day, kind) or _open_verification(db, account.id):
                return
            logger.info("scheduled clock-in %s %s", account_id, kind)
            result = clockin.submit_clock_in(db, account, kind, trigger="schedule")
            if kind == "HOLIDAY" and result.status in {clockin.SUCCESS, clockin.DUPLICATE}:
                # 休息日提醒：与 lele 同款，但我们的设计是提交休息卡而非跳过，
                # 所以在休息卡落库后告知“今天不用打卡”。
                notify(
                    f"工学云 {account.label or account.phone} 休息日",
                    f"{day} 法定假日，已提交休息卡，今日无需上下班打卡。",
                    event="holiday",
                    account_notify=account.notify,
                )

    def _cycle_due(self, account_id: int) -> bool:
        """Throttled generation trigger: right away, then every ~30 minutes."""
        now_mono = time.monotonic()
        last = self._cycle_last.get(account_id)
        if last is not None and now_mono - last < CYCLE_INTERVAL_SECONDS:
            return False
        self._cycle_last[account_id] = now_mono
        return True

    def _run_generation(self, account_id: int) -> None:
        with SessionLocal() as db:
            account = db.get(Account, account_id)
            if account is None or not account.enabled or not account.auto_reports:
                return
            try:
                summary = report_pipeline.ensure_cycle(db, account, step="all")
                if summary["generated"]:
                    logger.info("report cycle %s: generated %d", account_id, len(summary["generated"]))
                rolled = report_pipeline.rollover_if_complete(db, account)
                if rolled and rolled["generated"]:
                    logger.info(
                        "report cycle %s: rolled over to %s, generated %d",
                        account_id, rolled["month"], len(rolled["generated"]),
                    )
            except Exception as exc:  # noqa: BLE001 - keep the scheduler alive
                logger.warning("report cycle failed for %s: %s", account_id, type(exc).__name__)

    def _run_reports(self, account_id: int, now: dt.datetime) -> None:
        with SessionLocal() as db:
            account = db.get(Account, account_id)
            if account is None or not account.enabled or not account.auto_reports:
                return
            outcome = reports.run_due_queue(db, account, now)
            counts: dict[str, int] = {}
            for result in outcome["results"]:
                status = result.get("status", "unknown")
                counts[status] = counts.get(status, 0) + 1
            if counts:
                logger.info("report queue for %s (%s): %s", account_id, outcome["mode"], counts)

    def daily_summary(self) -> None:
        today = dt.datetime.now(self.settings.tz).date().isoformat()
        if self._last_summary_day == today:
            return
        self._last_summary_day = today
        # GitHub Issue 看板清理：只关自己开的（带 marker）超期任务，
        # 最新几个永远保留，避免误关正在等待验证的链接。
        try:
            from .github_notify import clean_old

            clean_old(keep_open_max=5, older_than_days=7)
        except Exception as exc:  # noqa: BLE001
            logger.info("github issue cleanup skipped: %s", type(exc).__name__)
        try:
            with SessionLocal() as db:
                rows = db.scalars(
                    select(Execution).where(Execution.target_date == today).where(Execution.kind != "QUERY")
                ).all()
                if not rows:
                    return
                counts: dict[str, int] = {}
                for row in rows:
                    counts[row.status] = counts.get(row.status, 0) + 1
                text = "；".join(f"{key}: {value}" for key, value in sorted(counts.items()))
                notify("工学云每日执行汇总", f"{today} 执行 {len(rows)} 次：{text}", event="daily_summary")
        except Exception as exc:  # noqa: BLE001
            logger.warning("daily summary failed: %s", type(exc).__name__)


_scheduler: AppScheduler | None = None
_guard = threading.Lock()


def get_scheduler() -> AppScheduler:
    global _scheduler
    with _guard:
        if _scheduler is None:
            _scheduler = AppScheduler()
        return _scheduler


def start_scheduler() -> None:
    get_scheduler().start()


def stop_scheduler() -> None:
    global _scheduler
    with _guard:
        if _scheduler is not None:
            _scheduler.shutdown()
            _scheduler = None


def summary_counts(db: Session) -> dict[str, Any]:
    """Small helper used by the dashboard endpoint and by tests."""
    today = dt.datetime.now(get_settings().tz).date().isoformat()
    rows = db.scalars(select(Execution).where(Execution.target_date == today)).all()
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.status] = counts.get(row.status, 0) + 1
    return {"date": today, "total": len(rows), "status": counts}
