"""Daily / weekly / monthly report assistance.

Flow: list existing reports → build a draft (template, optionally AI) → submit via
``practice/paper/v6/save`` → re-list to confirm. "Submitted" is only reported when
the report shows up in the list; the write itself is never retried.

Period semantics are taken from the newer repositories *and* the APK model:

* ``day``    — no start/end, only ``reportTime``;
* ``week``   — Monday 00:00:00 .. Sunday 23:59:59 plus ``weeks == "第N周"``,
               where N continues the submitted list (27xk / Huee1213 behaviour);
* ``month``  — only ``yearmonth == "YYYY-MM"``;
* ``summary``— same model, no period fields.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Any, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..gxy.client import GxyClient
from ..gxy.constants import REPORT_FORM_TYPES
from ..gxy.errors import GxyError
from ..models import Account, ReportDraft, ReportFormPreset, utcnow
from ..settings import get_settings
from . import ai, holidays, plans, runtime
from .notifier import notify

logger = logging.getLogger(__name__)

TYPE_LABELS = {"day": "日报", "week": "周报", "month": "月报", "summary": "总结"}
PERIOD_FMT = "%Y-%m-%d"
QUEUE_WINDOW = dt.timedelta(minutes=90)  # auto-upload window after due_at
CATCHUP_WINDOW = dt.timedelta(hours=24)  # never-attempted drafts missed by downtime


def _client(db: Session, account: Account) -> GxyClient:
    client = runtime.build_client(account)
    runtime.ensure_login(db, account, client)
    return client


def _plan_id(db: Session, account: Account, client: GxyClient) -> str:
    plan = runtime.cached_plan(account) or runtime.refresh_plan(db, account, client)
    if plan is None or not plan.plan_id:
        raise ValueError("账号下没有可用的实习计划")
    return plan.plan_id


def remote_reports(db: Session, account: Account, report_type: str) -> list[dict[str, Any]]:
    client = _client(db, account)
    return client.list_reports(report_type=report_type, plan_id=_plan_id(db, account, client))


def week_options(db: Session, account: Account) -> list[dict[str, Any]]:
    client = _client(db, account)
    return client.report_weeks()


# -------------------------------------------------- survey backfill (v3/update)
#
# Schools with questionnaire-style reports leave already-submitted, not-yet-
# reviewed reports without answers (submitted by older tooling or the app
# before the form existed). lele's ``update_report_survey_if_missing`` fixes
# them in place with ``practice/paper/v3/update`` — no delete, no re-submit.
# Same safety rules as submission: reviewed reports are locked, an untouched
# answer set is never rewritten, and the write is never blindly retried.


def _is_unreviewed(state: Any) -> bool:
    """未批阅判断：0 / "0" / None / "" 都算可改（接口可能回数字或字符串）。

    已批阅的报告服务端会拒改，且绝不能被我们碰——所以只放行明确的 0。
    """
    if state is None:
        return True
    if isinstance(state, str):
        return state.strip() in {"", "0"}
    try:
        return int(state) == 0
    except (TypeError, ValueError):
        return False


def backfill_missing_surveys(
    db: Session,
    account: Account,
    *,
    report_types: tuple[str, ...] = ("week", "month"),
    limit_per_type: int = 30,
) -> dict[str, Any]:
    """Fill missing questionnaire answers on submitted/unreviewed reports.

    Returns ``{"checked": n, "updated": [...], "skipped": {...}}``. One
    broken report must not stop the rest: every item is caught individually.
    """
    client = _client(db, account)
    plan_id = _plan_id(db, account, client)
    presets = form_preset_map(db, account)
    checked = 0
    updated: list[str] = []
    skipped: dict[str, int] = {}

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    for report_type in report_types:
        if report_type not in REPORT_FORM_TYPES:
            continue
        try:
            items = client.list_reports(report_type=report_type, plan_id=plan_id)
        except GxyError as exc:
            logger.info("survey backfill list failed (%s): %s", report_type, type(exc).__name__)
            continue
        for item in items[:limit_per_type]:
            if not isinstance(item, dict):
                continue
            # state: 0 = 未批阅（可改）；已批阅的绝不碰
            if not _is_unreviewed(item.get("state")):
                skip("reviewed")
                continue
            report_id = str(item.get("reportId") or "")
            if not report_id:
                skip("no_id")
                continue
            checked += 1
            try:
                detail = client.report_form(REPORT_FORM_TYPES[report_type], report_id=report_id)
            except GxyError as exc:
                logger.info("survey detail failed for %s: %s", report_id, type(exc).__name__)
                skip("detail_failed")
                continue
            template = detail.get("formFieldDtoList")
            if not isinstance(template, list) or not template:
                skip("no_survey")
                continue
            # 详情页再校验一次批阅状态（lele 同款双重保险）：列表可能缓存
            if not _is_unreviewed(detail.get("state")):
                skip("reviewed")
                continue
            existing = detail.get("fieldEntityList")
            if isinstance(existing, list) and existing and all(
                str(field.get("value") or "").strip()
                for field in existing
                if isinstance(field, dict)
            ) and len(existing) >= len(template):
                skip("already_filled")
                continue
            fields = [dict(field) for field in template if isinstance(field, dict)]
            filled = fill_form_values(fields, presets.get(report_type, {}))
            payload: dict[str, Any] = {
                "reportId": report_id,
                "planId": detail.get("planId") or plan_id,
                "reportType": detail.get("reportType") or report_type,
                "title": detail.get("title") or item.get("title") or "",
                "content": detail.get("content") or item.get("content") or "",
                "weeks": detail.get("weeks"),
                "yearmonth": detail.get("yearmonth"),
                "startTime": detail.get("startTime"),
                "endTime": detail.get("endTime"),
                "jobId": detail.get("jobId") or "",
                "attachments": detail.get("attachments") or "",
                "address": detail.get("address"),
                "longitude": detail.get("longitude"),
                "latitude": detail.get("latitude"),
                "formFieldDtoList": filled,
                "fieldEntityList": filled,
                "isWarning": 0,
            }
            try:
                response = client.save_report(payload, update=True)
            except GxyError as exc:
                logger.info("survey update failed for %s: %s", report_id, type(exc).__name__)
                skip("update_failed")
                continue
            if response.ok:
                updated.append(str(payload["title"]))
                logger.info("survey backfilled: %s", payload["title"])
            else:
                # v3/update rejected (school may not allow edits): keep the
                # original report untouched and report honestly.
                skip("rejected")
    return {"checked": checked, "updated": updated, "skipped": skipped}


# ------------------------------------------------------- school form presets
#
# 学校可能把报告配置成问卷式（提交体必须携带已作答的 formFieldDtoList，否则
# `practice/paper/v6/save` 直接 500 “学校设置了问卷式报告…”）。参考项目的做法
# 是生成前先把问卷模板拉下来填好答案：27xk 盲填 "b"，lele050505 勾选第一项。
# 本项目不盲填——生成日志时探测模板，有表单就让用户预设答案（按账号 + 报告
# 类型保存），生成/提交时套用；选择题没预设时才兑底勾第一项。


def form_field_key(field: Mapping[str, Any]) -> str:
    """Stable identity of a form field across template refreshes."""
    for key in ("fieldId", "id", "fieldName", "title", "name", "label"):
        value = field.get(key)
        if value is not None and str(value).strip():
            return str(value)
    return ""


def form_field_options(field: Mapping[str, Any]) -> list[dict[str, str]]:
    """Choice options of a form field: optionEntity first, optionJson fallback."""
    raw = field.get("optionEntity")
    if not isinstance(raw, list) or not raw:
        text = field.get("optionJson")
        if isinstance(text, str):
            try:
                raw = json.loads(text)
            except ValueError:
                raw = None
        elif isinstance(text, list):
            raw = text
    options: list[dict[str, str]] = []
    for item in raw or []:
        if not isinstance(item, Mapping):
            continue
        opt = str(item.get("opt") or item.get("value") or item.get("label") or "").strip()
        if not opt:
            continue
        label = str(item.get("optValue") or item.get("label") or item.get("value") or opt).strip()
        options.append({"value": opt, "label": label})
    return options


def fill_form_values(
    fields: list[dict[str, Any]], preset: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Apply preset answers, then default unanswered choices to the first option.

    Text fields with no preset stay empty (visible to the user before submit);
    choice fields default to their first option so a questionnaire-style school
    never rejects the save — the 27xk/lele050505 behaviour, but only where the
    template actually declares options.
    """
    preset = preset or {}
    filled: list[dict[str, Any]] = []
    for item in fields:
        field = dict(item)
        key = form_field_key(field)
        value = str(field.get("value") or "").strip()
        if not value and key and key in preset:
            value = str(preset.get(key) or "").strip()
        if not value:
            options = form_field_options(field)
            if options:
                value = options[0]["value"]
        field["value"] = value
        filled.append(field)
    return filled


def form_preset_map(db: Session, account: Account) -> dict[str, dict[str, str]]:
    """All saved presets: {report_type: {field key: value}}."""
    rows = db.scalars(
        select(ReportFormPreset).where(ReportFormPreset.account_id == account.id)
    ).all()
    return {
        row.report_type: {str(k): str(v) for k, v in (row.values or {}).items() if str(v).strip()}
        for row in rows
    }


def save_form_preset(
    db: Session, account: Account, report_type: str, values: Mapping[str, Any]
) -> dict[str, str]:
    if report_type not in REPORT_FORM_TYPES:
        raise ValueError("报告类型只能是 day/week/month/summary")
    clean = {str(k): str(v) for k, v in (values or {}).items() if str(v).strip()}
    row = db.scalar(
        select(ReportFormPreset)
        .where(ReportFormPreset.account_id == account.id)
        .where(ReportFormPreset.report_type == report_type)
    )
    if row is None:
        row = ReportFormPreset(account_id=account.id, report_type=report_type)
    row.values = clean
    db.add(row)
    db.commit()
    db.refresh(row)
    return clean


def probe_form_template(db: Session, account: Account, report_type: str) -> dict[str, Any]:
    """Fetch the school's form template for one report type (generation-time probe).

    Returns ``{fields, options, preset, has_form}`` where ``fields`` is the raw
    template with preset values applied (empty for un-preset fields). Raises
    ``ValueError`` when the account has no session — probing must never trigger
    a full login + captcha on its own.
    """
    if report_type not in REPORT_FORM_TYPES:
        raise ValueError("报告类型只能是 day/week/month/summary")
    if not account.session_enc:
        raise ValueError("尚未登录，无法获取学校表单模板")
    client = _client(db, account)
    data = client.report_form(REPORT_FORM_TYPES[report_type])
    raw = data.get("formFieldDtoList") if isinstance(data, dict) else None
    template = [dict(item) for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
    preset = form_preset_map(db, account).get(report_type, {})
    fields: list[dict[str, Any]] = []
    options: dict[str, list[dict[str, str]]] = {}
    for item in template:
        field = dict(item)
        key = form_field_key(field)
        opts = form_field_options(field)
        if key and opts:
            options[key] = opts
        if key and key in preset and not str(field.get("value") or "").strip():
            field["value"] = preset[key]
        fields.append(field)
    return {
        "report_type": report_type,
        "has_form": bool(fields),
        "fields": fields,
        "options": options,
        "preset": preset,
    }


def week_bounds(day: dt.date) -> tuple[str, str]:
    start = day - dt.timedelta(days=day.weekday())
    end = start + dt.timedelta(days=6)
    return f"{start:%Y-%m-%d} 00:00:00", f"{end:%Y-%m-%d} 23:59:59"


def month_bounds(day: dt.date) -> tuple[str, str]:
    first = day.replace(day=1)
    nxt = dt.date(first.year + 1, 1, 1) if first.month == 12 else dt.date(first.year, first.month + 1, 1)
    last = nxt - dt.timedelta(days=1)
    return f"{first:%Y-%m-%d}", f"{last:%Y-%m-%d}"


def period_key_for(report_type: str, day: dt.date) -> str:
    """Stable per-period dedup key: day=YYYY-MM-DD, week=ISO YYYY-Www, month=YYYY-MM."""
    if report_type == "week":
        iso = day.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    if report_type == "month":
        return f"{day:%Y-%m}"
    return f"{day:%Y-%m-%d}"


def _is_working(db: Session, account: Account, day: dt.date) -> bool:
    """Working day = not marked holiday/skip by weekdays + holiday calendar.

    When the yearly calendar is not ready yet (mode ``unknown``) we fall back to
    the account's weekly pattern instead of treating every day as working.
    """
    mode = holidays.day_schedule(db, account, day).get("mode")
    if mode in {"holiday", "skip"}:
        return False
    if mode == "work":
        return True
    allowed = {item.strip() for item in (account.weekdays or "").split(",") if item.strip()}
    return not allowed or str(day.isoweekday()) in allowed


def _last_working_day(db: Session, account: Account, candidates: list[dt.date]) -> dt.date:
    for day in reversed(candidates):
        if _is_working(db, account, day):
            return day
    return candidates[-1]


def _week_dates(day: dt.date) -> list[dt.date]:
    start = day - dt.timedelta(days=day.weekday())
    return [start + dt.timedelta(days=index) for index in range(7)]


def due_at_for(db: Session, account: Account, report_type: str, day: dt.date) -> dt.datetime:
    """Upload moment for one queued report (stored as aware UTC)."""
    local_tz = get_settings().tz

    def at(target: dt.date, hhmm: str) -> dt.datetime:
        try:
            hour, minute = (int(part) for part in (hhmm or "00:00").split(":", 1))
        except ValueError:
            hour, minute = 0, 0
        return dt.datetime(target.year, target.month, target.day, hour, minute, tzinfo=local_tz).astimezone(dt.timezone.utc)

    if report_type == "week":
        week = _week_dates(day)
        target = _last_working_day(db, account, week)
        raw = (account.report_week_day or "auto").strip()
        if raw != "auto" and raw.isdigit():
            target = next((item for item in week if item.isoweekday() == int(raw)), target)
        return at(target, account.report_week_time or "17:30")
    if report_type == "month":
        start_s, end_s = month_bounds(day)
        start_d, end_d = dt.date.fromisoformat(start_s), dt.date.fromisoformat(end_s)
        month_days = [start_d + dt.timedelta(days=index) for index in range((end_d - start_d).days + 1)]
        raw = (account.report_month_day or "auto").strip()
        if raw == "last":
            target = month_days[-1]
        elif raw.isdigit():
            target = month_days[min(int(raw), len(month_days)) - 1]
        else:
            target = _last_working_day(db, account, month_days)
        return at(target, account.report_month_time or "17:30")
    return at(day, account.report_time or "18:30")


def _draft_period(day: dt.date, report_type: str) -> tuple[str, str, str, str]:
    """(period_start, period_end, weeks, yearmonth) for the draft record."""
    if report_type == "day":
        stamp = f"{day:%Y-%m-%d}"
        return stamp, stamp, "", ""
    if report_type == "week":
        start, end = week_bounds(day)
        return start[:10], end[:10], "", ""
    if report_type == "month":
        start, end = month_bounds(day)
        return start, end, "", f"{day:%Y-%m}"
    return "", "", "", ""


def _request_period(day: dt.date, report_type: str, weeks_label: str) -> dict[str, Any]:
    if report_type == "week":
        start, end = week_bounds(day)
        period: dict[str, Any] = {"startTime": start, "endTime": end}
        if weeks_label:
            period["weeks"] = weeks_label
        return period
    if report_type == "month":
        return {"yearmonth": f"{day:%Y-%m}"}
    return {}


def _next_week_label(db: Session, account: Account, client: GxyClient | None = None, plan_id: str = "") -> str:
    """Continue the weekly numbering the account already uses.

    Local drafts count too, so bulk generation assigns 第N周 in order instead of
    reusing the remote list's last number for every week of the cycle.
    """
    last = 0
    if client is not None and plan_id:
        try:
            items = client.list_reports(report_type="week", plan_id=plan_id) or []
        except GxyError:
            items = []
        for item in items:
            if not isinstance(item, dict):
                continue
            digits = "".join(ch for ch in str(item.get("weeks") or "") if ch.isdigit())
            if digits:
                last = max(last, int(digits))
    for row in db.scalars(
        select(ReportDraft)
        .where(ReportDraft.account_id == account.id)
        .where(ReportDraft.report_type == "week")
    ).all():
        digits = "".join(ch for ch in (row.weeks or "") if ch.isdigit())
        if digits:
            last = max(last, int(digits))
    return f"第{last + 1}周"


def report_title(report_type: str, day: dt.date, weeks_label: str = "") -> str:
    if report_type == "week":
        return f"{weeks_label or '本周'}周记"
    if report_type == "month":
        return f"{day:%Y年%m月}实习月报"
    if report_type == "summary":
        return f"{day:%Y-%m-%d} 实习总结"
    return f"{day:%Y-%m-%d} 实习日报"


def _template(
    account: Account,
    report_type: str,
    day: dt.date,
    notes: str,
    plan_item: dict[str, Any] | None = None,
    *,
    variant_key: str = "",
) -> str:
    """Built-in template with deterministic rotation.

    lele keeps a rotating library so consecutive weeks never read identical;
    we pick a variant from ``variant_key`` (the period key) so regeneration of
    the same period is stable while different periods differ.
    """
    plan = account.plan or {}
    company = str(plan.get("createName") or plan.get("planName") or "")
    body_notes = notes.strip()
    if plan_item:
        tasks = "；".join(str(item) for item in (plan_item.get("tasks") or []))
        body_notes = body_notes or f"按计划完成：{tasks}。"
        if plan_item.get("theme"):
            body_notes = f"围绕「{plan_item['theme']}」，{body_notes}"
    body_notes = body_notes or "按计划完成岗位日常工作，遵守实习单位作息与安全规范。"
    label = TYPE_LABELS[report_type]

    variants = (
        [
            f"一、实习概况\n本{label}在实习岗位继续开展实习工作，严格遵守单位考勤与安全管理要求。",
            f"二、主要工作内容\n{body_notes}",
            "三、学习与收获\n熟悉了岗位日常工作流程，提升了沟通协作与问题处理能力，"
            "对专业知识的实际应用有了更具体的理解。",
            "四、问题与改进\n遇到不熟悉的任务时先查阅资料并向指导老师请教，"
            "后续将提前梳理任务清单，提高工作效率。",
            "五、下一步计划\n按实习计划推进后续任务，及时记录工作过程，"
            "保持与学校和实习单位的沟通。",
        ],
        [
            f"一、本周工作概述\n{label}围绕岗位职责有序开展工作，遵守单位各项规章制度与安全规范。",
            f"二、具体工作内容\n{body_notes}",
            "三、心得与成长\n通过实际动手，把课堂上学到的专业知识落到了具体场景中，"
            "也更清楚了理论与工程实践之间的差距。",
            "四、不足与改进\n对部分业务流程还不够熟练，已通过查阅文档与请教同事逐步补齐，"
            "后续会提前做好任务拆解与时间安排。",
            "五、后续安排\n继续按实习计划推进工作，定期向指导老师汇报进展，"
            "遇到问题及时沟通，确保任务按时完成。",
        ],
        [
            f"一、工作情况\n本{label}按计划在岗位上推进各项工作，考勤正常，未发生违规情况。",
            f"二、主要任务\n{body_notes}",
            "三、收获\n在任务执行过程中提升了独立排查问题的能力，"
            "对开发/业务流程（按岗位实际）有了更直观的认识。",
            "四、存在的问题\n初期对部分工具和流程不够熟悉导致效率偏低，"
            "现已整理成笔记，避免重复踩坑。",
            "五、工作计划\n下一步将围绕实习计划中的重点任务继续推进，"
            "并做好工作记录与阶段总结。",
        ],
        [
            f"一、总体情况\n{label}本周在实习岗位正常出勤，按要求完成各项工作任务。",
            f"二、工作内容\n{body_notes}",
            "三、学习体会\n将专业知识应用于实际工作，加深了对行业和岗位的理解，"
            "沟通与协作能力也得到了锻炼。",
            "四、改进方向\n面对新任务时先明确验收标准再动手，"
            "遇到卡点主动请教，减少无效返工。",
            "五、下周计划\n继续按实习计划落实任务，保持工作日志，"
            "同步进展给指导老师与学校。",
        ],
    )
    seed = variant_key or f"{report_type}:{day.isoformat()}"
    index = sum(ord(ch) for ch in seed) % len(variants)
    sections = list(variants[index])
    if company:
        sections.insert(0, f"实习单位：{company}")
    return "\n\n".join(sections)


def _shift_month(day: dt.date, delta: int) -> dt.date:
    total = day.year * 12 + day.month - 1 + delta
    return dt.date(total // 12, total % 12 + 1, 1)


def history_context(
    db: Session, account: Account, month: dt.date, *, months: int = 2
) -> list[str]:
    """Submitted log excerpts from the ``months`` months before ``month``.

    The "前情" reference for fresh generation: new logs continue the same
    project lines and tone instead of starting from scratch.  Only submitted
    drafts count (that is what the school has actually seen) and the excerpt
    sizes are bounded so the AI prompt stays small.
    """
    first = month.replace(day=1)
    start = _shift_month(first, -months)
    end = first - dt.timedelta(days=1)
    rows = db.scalars(
        select(ReportDraft)
        .where(ReportDraft.account_id == account.id)
        .where(ReportDraft.status == "submitted")
        .where(ReportDraft.period_start != "")
        .where(ReportDraft.period_start >= start.isoformat())
        .where(ReportDraft.period_start <= end.isoformat())
        .order_by(ReportDraft.period_start, ReportDraft.report_type)
    ).all()
    out: list[str] = []
    for row in rows:
        if row.report_type not in {"week", "month"}:
            continue
        excerpt = (row.content or "").strip().replace("\n", " ")[:220]
        out.append(
            f"【{row.period_start[:10]} {TYPE_LABELS.get(row.report_type, '')}】{row.title}：{excerpt}"
        )
    for row in [item for item in rows if item.report_type == "day"][-5:]:
        excerpt = (row.content or "").strip().replace("\n", " ")[:120]
        out.append(f"【{row.period_start[:10]} 日报】{excerpt}")
    return out[-14:]


def cycle_status(db: Session, account: Account) -> dict[str, Any]:
    """Rollover view of the draft queue: has the batch been used up yet?

    ``complete`` means every generated draft is submitted (the upload queue is
    empty) — the moment to roll over to ``next_month``: the month after the
    latest one with drafts (the current month when there are no drafts yet).
    """

    def bucket(row: ReportDraft) -> str:
        stamp = (row.period_start or "")[:7]
        if len(stamp) == 7:
            return stamp
        return f"{row.created_at:%Y-%m}" if row.created_at else ""

    rows = list(db.scalars(select(ReportDraft).where(ReportDraft.account_id == account.id)).all())
    months = sorted({bucket(row) for row in rows if bucket(row)})
    if not months:
        today = dt.datetime.now(get_settings().tz).date()
        current = f"{today:%Y-%m}"
        return {
            "month": current,
            "total": 0,
            "submitted": 0,
            "remaining": 0,
            "complete": False,
            "next_month": current,
        }
    submitted = sum(1 for row in rows if row.status == "submitted")
    return {
        "month": months[-1],
        "total": len(rows),
        "submitted": submitted,
        "remaining": len(rows) - submitted,
        "complete": submitted == len(rows),
        "next_month": f"{_shift_month(dt.date.fromisoformat(f'{months[-1]}-01'), 1):%Y-%m}",
    }


def build_draft(
    db: Session,
    account: Account,
    *,
    report_type: str,
    day: dt.date,
    notes: str = "",
    use_ai: bool = True,
    client: GxyClient | None = None,
) -> ReportDraft:
    if report_type not in REPORT_FORM_TYPES:
        raise ValueError("报告类型只能是 day/week/month/summary")

    period_key = period_key_for(report_type, day)
    existing = db.scalar(
        select(ReportDraft)
        .where(ReportDraft.account_id == account.id)
        .where(ReportDraft.report_type == report_type)
        .where(ReportDraft.period_key == period_key)
    )
    if existing is not None and existing.status == "submitted":
        raise ValueError("本期报告已上传，不能重新生成")

    weeks_label = ""
    form_fields: list[dict[str, Any]] = []
    plan_id = ""
    try:
        if client is None:
            # Never trigger a full login + captcha just to fetch optional form
            # fields. Accounts without a stored session can still generate a
            # draft from the plan/profile; the explicit "登录检测" creates the
            # session and the next draft will include the school form.
            if not account.session_enc:
                raise ValueError("尚未登录，跳过学校表单获取")
            client = _client(db, account)
        plan_id = _plan_id(db, account, client)
        # Fetch the school's dynamic form so the draft can be reviewed/filled.
        # Preset answers (saved by the generate wizard) are applied here; choice
        # fields without a preset default to their first option so a
        # questionnaire-style school never rejects the save. Text fields stay
        # empty for the user to review — 27xk writes "b" into every field, we
        # don't blindly do that.
        data = client.report_form(REPORT_FORM_TYPES[report_type])
        raw_fields = data.get("formFieldDtoList") if isinstance(data, dict) else None
        if isinstance(raw_fields, list):
            template = [dict(item) for item in raw_fields if isinstance(item, dict)]
            form_fields = fill_form_values(
                template, form_preset_map(db, account).get(report_type, {})
            )
    except (GxyError, ValueError) as exc:
        # 静默降级会造出“无表单草稿”（提交时靠 submit 的现场拉取兑底），
        # 但必须留痕，否则排查时看不到表单为什么没进草稿。
        logger.info(
            "draft form fetch skipped for %s/%s: %s",
            account.id, report_type, type(exc).__name__,
        )
        form_fields = []
    if report_type == "week":
        weeks_label = _next_week_label(db, account, client if isinstance(client, GxyClient) else None, plan_id)
        if existing is not None and existing.weeks:
            weeks_label = existing.weeks

    source = "template"

    content: str | None = None
    start, end, _weeks, yearmonth = _draft_period(day, report_type)
    plan, plan_item, _index = plans.item_for(db, account.id, day.isoformat())
    period_items = (
        plans.period_items(db, account.id, start or day.isoformat(), end or day.isoformat())
        if report_type in {"week", "month"}
        else []
    )
    recent_rows = db.scalars(
        select(ReportDraft)
        .where(ReportDraft.account_id == account.id)
        .where(ReportDraft.report_type == report_type)
        .order_by(ReportDraft.created_at.desc())
        .limit(3)
    ).all()
    recent = [f"{row.title}：{(row.content or '')[:180]}" for row in recent_rows]

    if use_ai:
        try:
            content = ai.write_report(
                db,
                account,
                report_type=report_type,
                day=day.isoformat(),
                plan_item=plan_item,
                period_items=period_items,
                recent=recent,
                history=history_context(db, account, day),
                notes=notes,
            )
            source = "ai"
        except ai.AIError as exc:
            logger.info("AI report generation fell back to template: %s", str(exc)[:120])
    if not content:
        content = _template(account, report_type, day, notes, plan_item, variant_key=period_key)

    draft = existing or ReportDraft(account_id=account.id, report_type=report_type)
    draft.title = report_title(report_type, day, weeks_label)
    draft.content = content
    draft.period_start = start
    draft.period_end = end
    draft.weeks = weeks_label
    draft.yearmonth = yearmonth
    draft.form_fields = form_fields
    draft.plan_id = plan.id if plan else None
    draft.plan_date = day.isoformat() if plan_item else ""
    draft.period_key = period_key
    draft.due_at = due_at_for(db, account, report_type, day)
    draft.source = source
    draft.status = "draft"
    draft.error = ""
    db.add(draft)
    db.commit()
    db.refresh(draft)
    return draft


def draft_view(draft: ReportDraft) -> dict[str, Any]:
    return {
        "id": draft.id,
        "account_id": draft.account_id,
        "report_type": draft.report_type,
        "title": draft.title,
        "content": draft.content,
        "period_start": draft.period_start,
        "period_end": draft.period_end,
        "yearmonth": draft.yearmonth,
        "weeks": draft.weeks,
        "period_key": draft.period_key or "",
        "due_at": _as_utc(draft.due_at).isoformat() if draft.due_at else None,
        "auto_upload": bool(draft.auto_upload),
        "upload_attempts": draft.upload_attempts or 0,
        "source": draft.source or "",
        "status": draft.status,
        "remote_report_id": draft.remote_report_id,
        "error": draft.error,
        "created_at": draft.created_at.isoformat() if draft.created_at else None,
        "submitted_at": draft.submitted_at.isoformat() if draft.submitted_at else None,
        "form_fields": draft.form_fields or [],
        "plan_id": draft.plan_id,
        "plan_date": draft.plan_date,
    }


def list_drafts(db: Session, account_id: int, limit: int = 30) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(ReportDraft)
        .where(ReportDraft.account_id == account_id)
        .order_by(ReportDraft.created_at.desc())
        .limit(limit)
    ).all()
    return [draft_view(row) for row in rows]


def _find_remote(reports: list[dict[str, Any]], draft: ReportDraft) -> dict[str, Any] | None:
    for item in reports:
        if not isinstance(item, dict):
            continue
        if str(item.get("title") or "") != draft.title:
            continue
        if str(item.get("reportType") or "") != draft.report_type:
            continue
        if draft.period_start and draft.report_type in {"week", "month"}:
            remote_start = str(item.get("startTime") or "")[:10]
            if remote_start and remote_start != draft.period_start[:10]:
                continue
        return item
    return None


def submit_draft(db: Session, draft: ReportDraft, *, trigger: str = "manual") -> dict[str, Any]:
    account = db.get(Account, draft.account_id)
    if account is None:
        raise ValueError("账号已被删除")
    if draft.status == "submitted":
        return {"status": "duplicate", "message": "该草稿已提交", "draft": draft_view(draft)}

    draft.upload_attempts = (draft.upload_attempts or 0) + 1
    draft.last_attempt_at = utcnow()
    db.add(draft)
    db.commit()

    execution = runtime.start_execution(
        db,
        account,
        kind="REPORT",
        subtype=draft.report_type,
        trigger=trigger,
        target_date=draft.period_key or draft.period_start or "",
        message=f"提交{TYPE_LABELS.get(draft.report_type, '报告')}",
    )
    try:
        client = _client(db, account)
        plan_id = _plan_id(db, account, client)

        day = dt.date.fromisoformat(draft.period_start) if draft.period_start else dt.date.today()
        weeks_label = draft.weeks
        if draft.report_type == "week" and not weeks_label:
            weeks_label = _next_week_label(db, account, client, plan_id)
        period = _request_period(day, draft.report_type, weeks_label)

        overrides: dict[str, Any] = {}
        job_id = str((account.job or {}).get("jobId") or "")
        if job_id:
            overrides["jobId"] = job_id

        # 提交前确保拿到学校最新的表单模板（lele submit_single_report 同款
        # "现拉"思路）：草稿可能生成于未登录/表单上线前，模板也可能已变更。
        # 拉取成功 → 新模板为底，草稿里已填的值按字段 key 叠加（保留用户编辑），
        # 再套预设与选择题默认；拉取失败 → 退回草稿已有字段，不阻断提交。
        draft_fields = [dict(item) for item in (draft.form_fields or []) if isinstance(item, dict)]
        template: list[dict[str, Any]] = []
        try:
            data = client.report_form(REPORT_FORM_TYPES[draft.report_type])
            raw = data.get("formFieldDtoList") if isinstance(data, dict) else None
            if isinstance(raw, list):
                template = [dict(item) for item in raw if isinstance(item, dict)]
            if template:
                logger.info(
                    "submit-time form fetch: draft %s got %d field(s) from server",
                    draft.id, len(template),
                )
        except Exception as exc:  # noqa: BLE001 - 表单拉取是尽力而为，绝不阻断提交
            logger.warning(
                "submit-time form fetch failed for draft %s, using stored fields: %s: %s",
                draft.id, type(exc).__name__, str(exc)[:160],
            )
        if template:
            # 用户在编辑器里改过的值优先于新模板的空值（按字段 key 对齐）。
            stored_values = {
                form_field_key(item): str(item.get("value") or "").strip()
                for item in draft_fields
                if form_field_key(item) and str(item.get("value") or "").strip()
            }
            for field in template:
                key = form_field_key(field)
                if key and not str(field.get("value") or "").strip() and key in stored_values:
                    field["value"] = stored_values[key]
            base = template
        else:
            base = draft_fields
        form_fields = fill_form_values(
            base, form_preset_map(db, account).get(draft.report_type, {})
        )
        draft.form_fields = form_fields  # keep the record of what was actually sent

        payload = client.build_report(
            plan_id=plan_id,
            report_type=draft.report_type,
            title=draft.title,
            content=draft.content,
            form_fields=form_fields,
            period=period,
            overrides=overrides,
        )
        response = client.save_report(payload)
        # Expired token: the write was rejected, so one re-login + resend is
        # safe (same rule as attendance). Token mode never auto-logs in.
        if response.code == 401 or (response.code not in (200,) and _is_auth_text(response.msg)):
            if runtime.login_mode(account) == "token":
                draft.status = "failed"
                draft.error = "token 已失效（Token 模式不会自动登录），请在账号设置里粘贴新 token"
                db.add(draft)
                db.commit()
                runtime.finish_execution(
                    db, execution, status="rejected", message=draft.error, account=account,
                )
                return {"status": "rejected", "message": draft.error, "draft": draft_view(draft)}
            try:
                runtime.login_account(db, account, client)
                response = client.save_report(payload)
            except GxyError as exc:
                draft.status = "failed"
                draft.error = f"刷新登录后重试失败：{runtime.safe_error_message(exc)}"
                db.add(draft)
                db.commit()
                runtime.finish_execution(db, execution, status="failed", message=draft.error, account=account)
                return {"status": "failed", "message": draft.error, "draft": draft_view(draft)}
        if not response.ok:
            draft.status = "failed"
            draft.error = f"code={response.code} msg={response.msg}"
            db.add(draft)
            db.commit()
            runtime.finish_execution(
                db, execution, status="rejected",
                message=f"报告提交被拒绝：{draft.error}", account=account,
            )
            return {"status": "rejected", "message": draft.error, "draft": draft_view(draft)}

        reports = client.list_reports(report_type=draft.report_type, plan_id=plan_id)
        remote = _find_remote(reports, draft)
        if remote:
            draft.status = "submitted"
            draft.remote_report_id = str(remote.get("reportId") or "")
            draft.submitted_at = utcnow()
            draft.error = ""
            db.add(draft)
            db.commit()
            runtime.finish_execution(
                db, execution, status="success",
                message=f"{draft.title} 已提交并回查确认", account=account,
            )
            notify(
                f"工学云 {account.label or account.phone} 报告已提交",
                f"{draft.title} 已提交并在列表中确认。",
                event="daily_summary",
                account_notify=account.notify,
            )
            return {"status": "success", "message": "报告已提交并确认", "draft": draft_view(draft)}

        # "Accepted but unconfirmed" is a failure state, never left in the
        # queue as pending: the queue must not blindly re-write the same report.
        draft.status = "failed"
        draft.error = "请求已被接受，但未在报告列表中确认，请手动核对"
        db.add(draft)
        db.commit()
        runtime.finish_execution(
            db, execution, status="submitted_unconfirmed",
            message="接口返回成功，但报告列表中未查到", account=account,
        )
        return {
            "status": "submitted_unconfirmed",
            "message": "请求已被接受，但未在报告列表中确认，请手动核对",
            "draft": draft_view(draft),
        }
    except (GxyError, ValueError) as exc:
        draft.status = "failed"
        draft.error = runtime.safe_error_message(exc)
        db.add(draft)
        db.commit()
        runtime.finish_execution(db, execution, status="failed", message=draft.error, account=account)
        return {"status": "failed", "message": draft.error, "draft": draft_view(draft)}


def _is_auth_text(msg: str) -> bool:
    return "token" in str(msg or "").lower() or "登录" in str(msg or "")


def _report_exists_today(
    client: GxyClient, plan_id: str, report_type: str, day: dt.date
) -> bool:
    try:
        items = client.list_reports(report_type=report_type, plan_id=plan_id) or []
    except GxyError:
        return False
    for item in items:
        if not isinstance(item, dict):
            continue
        if report_type == "day":
            stamp = str(item.get("createTime") or item.get("reportTime") or "")[:10]
            if stamp == f"{day:%Y-%m-%d}":
                return True
        elif report_type == "week":
            start = str(item.get("startTime") or "")[:10]
            if start == week_bounds(day)[0][:10]:
                return True
        elif report_type == "month":
            if str(item.get("yearmonth") or "")[:7] == f"{day:%Y-%m}":
                return True
    return False


# --------------------------------------------------------------- upload queue


def active_types(account: Account) -> list[str]:
    raw = [item.strip() for item in (account.report_types or "").split(",") if item.strip()]
    return [item for item in raw if item in REPORT_FORM_TYPES]


def _as_utc(value: dt.datetime) -> dt.datetime:
    # SQLite returns naive datetimes even for timezone=True columns.
    return value if value.tzinfo is not None else value.replace(tzinfo=dt.timezone.utc)


def pending_drafts(
    db: Session, account: Account, report_types: list[str] | None = None, *, include_failed: bool = False
) -> list[ReportDraft]:
    types = report_types if report_types is not None else active_types(account)
    if not types:
        return []
    statuses = ["draft", "failed"] if include_failed else ["draft"]
    return list(
        db.scalars(
            select(ReportDraft)
            .where(ReportDraft.account_id == account.id)
            .where(ReportDraft.report_type.in_(types))
            .where(ReportDraft.status.in_(statuses))
            .order_by(ReportDraft.due_at.is_(None), ReportDraft.due_at, ReportDraft.id)
        ).all()
    )


def due_queue(db: Session, account: Account, now: dt.datetime | None = None) -> list[ReportDraft]:
    """Drafts whose upload time arrived. Window-limited so history never storms."""
    now = now or dt.datetime.now(get_settings().tz)
    rows: list[ReportDraft] = []
    for draft in pending_drafts(db, account):
        if not draft.auto_upload or draft.due_at is None:
            continue
        age = now - _as_utc(draft.due_at)
        if age < dt.timedelta(0):
            continue
        if age <= QUEUE_WINDOW or (draft.upload_attempts == 0 and age <= CATCHUP_WINDOW):
            rows.append(draft)
    return rows


def run_due_queue(db: Session, account: Account, now: dt.datetime | None = None) -> dict[str, Any]:
    """Scheduler entry: upload (auto mode) or remind once (manual mode).

    Generation is *not* triggered here on purpose: drafts must already exist
    (the daily cycle job and the wizard own generation).
    """
    now = now or dt.datetime.now(get_settings().tz)
    mode = (account.report_mode or "manual").lower()
    results: list[dict[str, Any]] = []
    for draft in due_queue(db, account, now):
        if mode == "auto":
            results.append(submit_draft(db, draft, trigger="schedule"))
            continue
        already_reminded = draft.last_attempt_at is not None
        draft.last_attempt_at = utcnow()
        db.add(draft)
        db.commit()
        if not already_reminded:
            notify(
                f"工学云 {account.label or account.phone} 报告待上传",
                f"{draft.title}（{TYPE_LABELS.get(draft.report_type, '报告')}）已到上传时间，"
                "当前为手动模式，请到报告中心一键上传。",
                event="daily_summary",
                account_notify=account.notify,
            )
        results.append({"report_type": draft.report_type, "status": "reminder", "draft": draft_view(draft)})
    return {"mode": mode, "results": results}


def upload_now(
    db: Session,
    account: Account,
    report_types: list[str],
    *,
    include_overdue: bool = True,
    trigger: str = "quick",
) -> list[dict[str, Any]]:
    """Quick buttons: submit the current period's drafts plus overdue/failed ones."""
    now = dt.datetime.now(get_settings().tz)
    today = now.date()
    results: list[dict[str, Any]] = []
    for draft in pending_drafts(db, account, report_types, include_failed=True):
        current = draft.period_key == period_key_for(draft.report_type, today)
        due_reached = draft.due_at is not None and _as_utc(draft.due_at) <= now
        if not current and not (include_overdue and due_reached):
            continue
        results.append(submit_draft(db, draft, trigger=trigger))
    return results
