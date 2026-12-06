"""Generate pipeline for the report queue.

Cascade (mirrors the onboarding wizard exactly):

  plan  → 月度规划 ``ReportPlan(kind="month")`` + 月报草稿
  weeks → 当月每个（未结束的）周一份周报草稿，按时间顺序生成以顺延「第N周」
  days  → 每个工作日一份日报草稿，内容回应当周任务（build_draft 串上下文）

Everything is idempotent on ``(account, report_type, period_key)``: existing
rows are reused, submitted rows are locked, ``force`` regenerates unsubmitted
rows only. Generation never uploads — the upload queue owns that side of the
loop, so "上传时永远不需要现场生成" holds as long as the cycle job ran.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Account, ReportDraft, ReportPlan
from ..settings import get_settings
from . import plans, reports

logger = logging.getLogger(__name__)

STEPS = ("plan", "weeks", "days")


def _month_range(day: dt.date) -> tuple[dt.date, dt.date]:
    start_s, end_s = reports.month_bounds(day)
    return dt.date.fromisoformat(start_s), dt.date.fromisoformat(end_s)


def _week_mondays(start: dt.date, end: dt.date) -> list[dt.date]:
    """Mondays of every week that intersects [start, end] (Mon-based weeks)."""
    cursor = start - dt.timedelta(days=start.weekday())
    out: list[dt.date] = []
    while cursor <= end:
        out.append(cursor)
        cursor += dt.timedelta(days=7)
    return out


def ensure_cycle(
    db: Session,
    account: Account,
    *,
    month: dt.date | None = None,
    step: str = "all",
    force: bool = False,
    use_ai: bool = True,
    backfill_from: str | None = None,
) -> dict[str, Any]:
    """Generate the month's queue. Idempotent; safe to call as often as wanted.

    ``backfill_from`` (``YYYY-MM-DD``) lifts the "history is never generated"
    guard for periods on/after that date — the lele ``REPORT_START_DATE``
    behaviour: missed weeks/days/months from the given date onwards are
    generated (and, in auto mode, uploaded by the queue) instead of skipped.
    Without it the historical guard stays: no accidental backfill storms.
    """
    if step not in ("all", *STEPS):
        raise ValueError("step 只能是 all / plan / weeks / days")
    if backfill_from:
        try:
            floor = dt.date.fromisoformat(backfill_from)
        except ValueError as exc:
            raise ValueError("backfill_from 格式应为 YYYY-MM-DD") from exc
    else:
        floor = None
    today = dt.datetime.now(get_settings().tz).date()
    anchor = month or today.replace(day=1)
    month_start, month_end = _month_range(anchor)
    summary: dict[str, Any] = {
        "month": f"{anchor:%Y-%m}",
        "step": step,
        "backfill_from": backfill_from or "",
        "plan": None,
        "generated": [],
        "reused": [],
        "locked": [],
    }

    # The month outline is the source for everything below, so every step
    # makes sure it exists first (the wizard runs plan → weeks → days anyway).
    if step in ("all", "plan") or _needs_plan(db, account, month_start, month_end):
        summary["plan"] = _ensure_month_plan(db, account, month_start, use_ai)

    if step in ("all", "plan"):
        # 月报：围绕整月主题汇总；当月或未来月才生成。设置 backfill_from 时，
        # 起始日期所在月及之后的历史月也允许生成（手动补交）。
        if month_end >= today or (floor is not None and month_end >= floor):
            _ensure(db, account, "month", anchor, force=force, use_ai=use_ai, summary=summary)

    if step in ("all", "weeks"):
        for monday in _week_mondays(month_start, month_end):
            week_end = monday + dt.timedelta(days=6)
            if week_end < today and not (floor is not None and week_end >= floor):
                continue  # 整周已过去的不自动生成（补录走手动/backfill_from）
            _ensure(db, account, "week", monday, force=force, use_ai=use_ai, summary=summary)

    if step in ("all", "days"):
        for iso in plans.working_days(month_start, month_end, account.weekdays):
            day = dt.date.fromisoformat(iso)
            if day < today and not (floor is not None and day >= floor):
                continue
            _ensure(db, account, "day", day, force=force, use_ai=use_ai, summary=summary)

    return summary


def _needs_plan(db: Session, account: Account, month_start: dt.date, month_end: dt.date) -> bool:
    return _find_month_plan(db, account, month_start, month_end) is None


def _find_month_plan(db: Session, account: Account, month_start: dt.date, month_end: dt.date) -> ReportPlan | None:
    return db.scalar(
        select(ReportPlan)
        .where(ReportPlan.account_id == account.id)
        .where(ReportPlan.kind == "month")
        .where(ReportPlan.status == "active")
        .where(ReportPlan.start_date <= month_start.isoformat())
        .where(ReportPlan.end_date >= month_end.isoformat())
    )


def _ensure_month_plan(
    db: Session, account: Account, month_start: dt.date, use_ai: bool
) -> dict[str, Any]:
    _, month_end_s = reports.month_bounds(month_start)
    existing = _find_month_plan(db, account, month_start, dt.date.fromisoformat(month_end_s))
    if existing is not None:
        return {"created": False, "plan": plans.plan_view(db, existing)}
    plan = plans.create_outline(
        db,
        account,
        kind="month",
        start=month_start,
        use_ai=use_ai,
        history=reports.history_context(db, account, month_start),
    )
    logger.info("month outline created for account %s: %s", account.id, plan.title)
    return {"created": True, "plan": plans.plan_view(db, plan)}


def _ensure(
    db: Session,
    account: Account,
    report_type: str,
    day: dt.date,
    *,
    force: bool,
    use_ai: bool,
    summary: dict[str, Any],
) -> None:
    key = reports.period_key_for(report_type, day)
    existing = db.scalar(
        select(ReportDraft)
        .where(ReportDraft.account_id == account.id)
        .where(ReportDraft.report_type == report_type)
        .where(ReportDraft.period_key == key)
    )
    if existing is not None and existing.status == "submitted":
        summary["locked"].append(reports.draft_view(existing))
        return
    if existing is not None and not force:
        summary["reused"].append(reports.draft_view(existing))
        return
    draft = reports.build_draft(db, account, report_type=report_type, day=day, use_ai=use_ai)
    summary["generated"].append(reports.draft_view(draft))


def rollover_if_complete(db: Session, account: Account) -> dict[str, Any] | None:
    """Once the latest batch is fully uploaded, generate the next month's queue.

    The scheduler (auto mode) calls this so the queue rolls over right when the
    last report is used up instead of waiting for the calendar month to change.
    Returns the ensure_cycle summary, or None when there is nothing to roll.
    """
    status = reports.cycle_status(db, account)
    if not status["complete"]:
        return None
    anchor = dt.date.fromisoformat(f"{status['next_month']}-01")
    logger.info("report cycle %s rolls over to %s", account.id, status["next_month"])
    return ensure_cycle(db, account, month=anchor, step="all")
