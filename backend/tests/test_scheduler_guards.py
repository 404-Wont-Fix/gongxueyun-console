"""The auto clock-in switch must gate every scheduled write.

"它不会自己触发吧" — these tests answer that with code rather than with reading:
with ``auto_clock_in`` off, a due slot on an allowed weekday must not schedule
anything; with it on, the same slot must; and an open verification task blocks
scheduling entirely (so a pending human step is never raced by a bot).
"""

from __future__ import annotations

import datetime as dt

from app.services import clockin
from app.services.scheduler import AppScheduler
from app.settings import get_settings
from app.models import VerificationSession


def _scheduler() -> AppScheduler:
    # SCHEDULER_ENABLED=false in tests → ``_submit`` runs jobs inline instead of
    # queueing them, so assertions are synchronous.
    return AppScheduler()


def _make_due(account, db, *, auto: bool) -> dt.datetime:
    settings = get_settings()
    now = dt.datetime.now(settings.tz)
    account.enabled = True
    account.auto_clock_in = auto
    account.calendar_enabled = False  # 只按 weekday 判定，避免年度日历未就绪
    account.weekdays = "1,2,3,4,5,6,7"
    account.morning_enabled = True
    account.evening_enabled = True
    account.morning_time = now.strftime("%H:%M")  # 正好落在到期窗口里
    account.evening_time = "18:00"
    db.add(account)
    db.commit()
    return now


def test_tick_schedules_nothing_when_auto_clock_in_is_off(db, account, monkeypatch):
    now = _make_due(account, db, auto=False)
    scheduled: list[tuple] = []
    monkeypatch.setattr(clockin, "submit_clock_in", lambda *a, **k: scheduled.append(a))

    _scheduler().tick()

    assert scheduled == [], "关闭自动打卡时不得排程任何打卡"


def test_plan_clock_ins_schedules_when_auto_clock_in_is_on(db, account, monkeypatch):
    now = _make_due(account, db, auto=True)
    scheduled: list[tuple] = []
    monkeypatch.setattr(clockin, "submit_clock_in", lambda *a, **k: scheduled.append(a))

    _scheduler()._plan_clock_ins(db, account, now)

    assert len(scheduled) == 1
    assert scheduled[0][2] == "START"  # (db, account, kind, ...)


def test_plan_clock_ins_skips_while_a_verification_is_open(db, account, monkeypatch):
    now = _make_due(account, db, auto=True)
    session = VerificationSession(
        account_id=account.id,
        kind="START",
        target_date=now.date().isoformat(),
        verification_type="account",
        state="awaiting_verification",
        payload_enc="",
        expires_at=now.timestamp() + 1800,
    )
    db.add(session)
    db.commit()

    scheduled: list[tuple] = []
    monkeypatch.setattr(clockin, "submit_clock_in", lambda *a, **k: scheduled.append(a))

    _scheduler()._plan_clock_ins(db, account, now)

    assert scheduled == [], "有待验证任务时不得自动补打卡"


def test_plan_clock_ins_skips_a_disabled_weekday(db, account, monkeypatch):
    now = _make_due(account, db, auto=True)
    # 把今天排除掉
    account.weekdays = ",".join(
        str(i) for i in range(1, 8) if i != now.date().isoweekday()
    )
    db.add(account)
    db.commit()

    scheduled: list[tuple] = []
    monkeypatch.setattr(clockin, "submit_clock_in", lambda *a, **k: scheduled.append(a))

    _scheduler()._plan_clock_ins(db, account, now)

    assert scheduled == []
