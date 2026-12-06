"""Report listing, drafting and submission."""

from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import select

from ..gxy.errors import GxyError
from ..models import ReportDraft
from ..services import report_pipeline, reports, runtime
from ..settings import get_settings
from .deps import CurrentUser, DbSession, account_for_user
from .schemas import (
    ReportCycleRequest,
    ReportDraftRequest,
    ReportDraftUpdate,
    ReportFormPresetIn,
    ReportUploadNowRequest,
)

router = APIRouter(tags=["reports"])


def _draft_for_user(db, user, draft_id: int) -> ReportDraft:
    draft = db.get(ReportDraft, draft_id)
    if draft is None:
        raise HTTPException(404, "草稿不存在")
    account_for_user(db, user, draft.account_id)
    return draft


@router.get("/accounts/{account_id}/reports")
def list_remote_reports(
    account_id: int,
    user: CurrentUser,
    db: DbSession,
    type: str = Query(default="day"),
) -> dict:
    account = account_for_user(db, user, account_id)
    try:
        items = reports.remote_reports(db, account, type)
    except (GxyError, ValueError) as exc:
        raise HTTPException(400, runtime.safe_error_message(exc)) from exc
    return {
        "type": type,
        "items": [
            {
                "reportId": item.get("reportId"),
                "title": item.get("title"),
                "reportType": item.get("reportType"),
                "state": item.get("state"),
                "createTime": item.get("createTime"),
                "startTime": item.get("startTime"),
                "endTime": item.get("endTime"),
                "content": (item.get("content") or "")[:400],
            }
            for item in items
            if isinstance(item, dict)
        ],
    }


@router.get("/accounts/{account_id}/reports/weeks")
def list_weeks(account_id: int, user: CurrentUser, db: DbSession) -> dict:
    account = account_for_user(db, user, account_id)
    try:
        return {"weeks": reports.week_options(db, account)}
    except (GxyError, ValueError) as exc:
        raise HTTPException(400, runtime.safe_error_message(exc)) from exc


@router.get("/accounts/{account_id}/reports/form-schema")
def report_form_schema(
    account_id: int,
    user: CurrentUser,
    db: DbSession,
    type: str = Query(default="day"),
) -> dict:
    """Generation-time probe: the school's questionnaire template for one type.

    Empty ``fields`` means no form is configured (plain report)."""
    account = account_for_user(db, user, account_id)
    try:
        return reports.probe_form_template(db, account, type)
    except (GxyError, ValueError) as exc:
        raise HTTPException(400, runtime.safe_error_message(exc)) from exc


@router.get("/accounts/{account_id}/reports/form-presets")
def get_form_presets(account_id: int, user: CurrentUser, db: DbSession) -> dict:
    account = account_for_user(db, user, account_id)
    return {"presets": reports.form_preset_map(db, account)}


@router.put("/accounts/{account_id}/reports/form-presets/{report_type}")
def put_form_preset(
    account_id: int,
    report_type: str,
    payload: ReportFormPresetIn,
    user: CurrentUser,
    db: DbSession,
) -> dict:
    account = account_for_user(db, user, account_id)
    try:
        values = reports.save_form_preset(db, account, report_type, payload.values)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"report_type": report_type, "values": values}


@router.get("/accounts/{account_id}/drafts")
def list_drafts(
    account_id: int, user: CurrentUser, db: DbSession, limit: int = Query(default=200, le=500)
) -> list[dict]:
    account = account_for_user(db, user, account_id)
    return reports.list_drafts(db, account.id, limit=limit)


@router.post("/accounts/{account_id}/drafts", status_code=201)
def create_draft(account_id: int, payload: ReportDraftRequest, user: CurrentUser, db: DbSession) -> dict:
    account = account_for_user(db, user, account_id)
    try:
        day = dt.date.fromisoformat(payload.day) if payload.day else dt.date.today()
    except ValueError as exc:
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD") from exc
    draft = reports.build_draft(
        db, account, report_type=payload.report_type, day=day, notes=payload.notes, use_ai=payload.use_ai
    )
    return reports.draft_view(draft)


@router.patch("/drafts/{draft_id}")
def update_draft(draft_id: int, payload: ReportDraftUpdate, user: CurrentUser, db: DbSession) -> dict:
    draft = _draft_for_user(db, user, draft_id)
    if draft.status == "submitted":
        raise HTTPException(409, "已提交的草稿不能再修改")
    if payload.title is not None:
        draft.title = payload.title[:200]
    if payload.content is not None:
        draft.content = payload.content
    if payload.form_fields is not None:
        draft.form_fields = payload.form_fields
    db.add(draft)
    db.commit()
    db.refresh(draft)
    return reports.draft_view(draft)


@router.post("/drafts/{draft_id}/submit")
def submit_draft(draft_id: int, user: CurrentUser, db: DbSession) -> dict:
    draft = _draft_for_user(db, user, draft_id)
    if not draft.content.strip():
        raise HTTPException(400, "正文不能为空")
    result = reports.submit_draft(db, draft)
    return result


@router.post("/accounts/{account_id}/reports/generate-cycle")
def generate_cycle(
    account_id: int, payload: ReportCycleRequest, user: CurrentUser, db: DbSession
) -> dict:
    """Run the generate cascade. The wizard calls it per step (plan/weeks/days)."""
    account = account_for_user(db, user, account_id)
    month = dt.date.fromisoformat(f"{payload.month}-01") if payload.month else None
    try:
        return report_pipeline.ensure_cycle(
            db,
            account,
            month=month,
            step=payload.step,
            force=payload.force,
            use_ai=payload.use_ai,
            backfill_from=payload.backfill_from,
        )
    except (GxyError, ValueError) as exc:
        raise HTTPException(400, runtime.safe_error_message(exc)) from exc


@router.post("/accounts/{account_id}/reports/backfill-surveys")
def backfill_surveys(account_id: int, user: CurrentUser, db: DbSession) -> dict:
    """In-place questionnaire backfill for submitted/unreviewed reports."""
    account = account_for_user(db, user, account_id)
    try:
        return reports.backfill_missing_surveys(db, account)
    except (GxyError, ValueError) as exc:
        raise HTTPException(400, runtime.safe_error_message(exc)) from exc


@router.get("/accounts/{account_id}/reports/cycle-status")
def reports_cycle_status(account_id: int, user: CurrentUser, db: DbSession) -> dict:
    """Queue rollover view: used-up batch + the month the next batch covers."""
    account = account_for_user(db, user, account_id)
    return reports.cycle_status(db, account)


@router.post("/accounts/{account_id}/reports/upload-now")
def upload_reports_now(
    account_id: int, payload: ReportUploadNowRequest, user: CurrentUser, db: DbSession
) -> dict:
    """Quick buttons: upload due/current drafts of a type (includes failed retries)."""
    account = account_for_user(db, user, account_id)
    types = ["day", "week", "month"] if payload.type == "all" else [payload.type]
    try:
        results = reports.upload_now(db, account, types, include_overdue=payload.include_overdue)
    except (GxyError, ValueError) as exc:
        raise HTTPException(400, runtime.safe_error_message(exc)) from exc
    return {"results": results}


@router.post("/drafts/{draft_id}/regenerate")
def regenerate_draft(draft_id: int, user: CurrentUser, db: DbSession) -> dict:
    draft = _draft_for_user(db, user, draft_id)
    if draft.status == "submitted":
        raise HTTPException(409, "已上传的报告不能重新生成")
    account = account_for_user(db, user, draft.account_id)
    day = dt.date.fromisoformat(draft.period_start or f"{dt.date.today():%Y-%m-%d}")
    try:
        updated = reports.build_draft(db, account, report_type=draft.report_type, day=day, use_ai=True)
    except (GxyError, ValueError) as exc:
        raise HTTPException(400, runtime.safe_error_message(exc)) from exc
    return reports.draft_view(updated)


@router.delete("/drafts/{draft_id}")
def delete_draft(draft_id: int, user: CurrentUser, db: DbSession) -> dict:
    draft = _draft_for_user(db, user, draft_id)
    if draft.status == "submitted":
        raise HTTPException(409, "已提交的草稿不能删除")
    db.delete(draft)
    db.commit()
    return {"message": "已删除"}


@router.get("/accounts/{account_id}/reports/summary")
def report_summary(account_id: int, user: CurrentUser, db: DbSession) -> dict:
    """Counts by type from the local draft table (remote list is paginated)."""
    account = account_for_user(db, user, account_id)
    rows = db.scalars(select(ReportDraft).where(ReportDraft.account_id == account.id)).all()
    counts: dict[str, int] = {}
    for row in rows:
        if row.status == "submitted":
            counts[row.report_type] = counts.get(row.report_type, 0) + 1
    return {"submitted": counts, "timezone": str(get_settings().tz)}
