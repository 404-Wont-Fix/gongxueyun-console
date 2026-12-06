"""Batch rollover ("用完最后一个") and history-referenced generation."""

from __future__ import annotations

import datetime as dt

from app.models import ReportDraft
from app.services import ai, report_pipeline, reports


def _draft(
    db,
    account,
    *,
    report_type: str = "day",
    period_start: str,
    status: str = "submitted",
    title: str = "记",
    content: str = "今天继续推进项目，完成了接口联调。",
):
    row = ReportDraft(
        account_id=account.id,
        report_type=report_type,
        title=title,
        content=content,
        period_start=period_start,
        period_end=period_start,
        period_key=period_start,
        status=status,
    )
    db.add(row)
    db.commit()
    return row


# ------------------------------------------------------------- cycle status


def test_cycle_status_complete_when_queue_is_empty(db, account):
    _draft(db, account, period_start="2026-03-02")
    _draft(db, account, report_type="week", period_start="2026-03-02")
    status = reports.cycle_status(db, account)
    assert status["month"] == "2026-03"
    assert status["complete"] is True
    assert status["total"] == 2 and status["submitted"] == 2
    assert status["next_month"] == "2026-04"


def test_cycle_status_incomplete_with_pending_drafts(db, account):
    _draft(db, account, period_start="2026-03-02")
    _draft(db, account, period_start="2026-03-03", status="draft")
    status = reports.cycle_status(db, account)
    assert status["complete"] is False
    assert status["remaining"] == 1


def test_cycle_status_pending_in_earlier_bucket_still_blocks(db, account):
    # A cross-month week can sit in an earlier bucket; the queue is not empty.
    _draft(db, account, period_start="2026-03-02")
    _draft(db, account, report_type="week", period_start="2026-02-23", status="draft")
    assert reports.cycle_status(db, account)["complete"] is False


def test_cycle_status_without_drafts_targets_current_month(db, account):
    today = dt.datetime.now().date()
    status = reports.cycle_status(db, account)
    assert status["complete"] is False
    assert status["next_month"] == f"{today:%Y-%m}"


# ----------------------------------------------------------- history + roll


def test_history_context_two_months_submitted_only(db, account):
    _draft(db, account, report_type="month", period_start="2026-01-01", title="一月月报", content="一月做了A项目")
    _draft(db, account, report_type="week", period_start="2026-02-02", title="第5周周记", content="推进B模块")
    _draft(db, account, period_start="2026-02-10", content="日报正文C")
    _draft(db, account, report_type="month", period_start="2026-02-01", status="draft", content="未提交不应出现")
    _draft(db, account, period_start="2026-03-02", content="当月的不应出现")

    history = reports.history_context(db, account, dt.date(2026, 3, 1))
    joined = "\n".join(history)
    assert "一月做了A项目" in joined
    assert "推进B模块" in joined
    assert "日报正文C" in joined
    assert "未提交不应出现" not in joined
    assert "当月的不应出现" not in joined


def test_build_draft_passes_history_to_ai(db, account, monkeypatch):
    captured: dict = {}

    def fake_write_report(db_arg, account_arg, **kwargs):
        captured.update(kwargs)
        return "生成的正文"

    monkeypatch.setattr(ai, "write_report", fake_write_report)
    _draft(db, account, report_type="month", period_start="2026-02-01", title="二月月报", content="二月主线X")
    reports.build_draft(db, account, report_type="day", day=dt.date(2026, 3, 2), use_ai=True)
    assert any("二月主线X" in line for line in captured["history"])


def test_rollover_generates_next_month_once_used_up(db, account, monkeypatch):
    calls: list = []
    monkeypatch.setattr(
        report_pipeline,
        "ensure_cycle",
        lambda db_arg, account_arg, **kwargs: calls.append(kwargs) or {"generated": ["x"]},
    )

    assert report_pipeline.rollover_if_complete(db, account) is None  # no drafts yet
    _draft(db, account, period_start="2026-03-02", status="draft")
    assert report_pipeline.rollover_if_complete(db, account) is None  # still pending
    assert calls == []

    from app.models import ReportDraft as RD
    from sqlalchemy import update as sa_update

    db.execute(sa_update(RD).where(RD.account_id == account.id).values(status="submitted"))
    db.commit()
    summary = report_pipeline.rollover_if_complete(db, account)
    assert summary == {"generated": ["x"]}
    assert calls and calls[0]["month"] == dt.date(2026, 4, 1)
    assert calls[0]["step"] == "all"


def test_ai_prompts_carry_history_with_continuity_hint(db, account, monkeypatch):
    captured: dict = {}

    def fake_chat(db_arg, messages, **kwargs):
        captured["messages"] = messages
        return '{"title":"计划","items":[{"date":"2026-04-01","theme":"t","tasks":["a"],"key_points":"k"}]}'

    monkeypatch.setattr(ai, "chat", fake_chat)
    ai.generate_outline(
        db,
        account,
        kind="month",
        start_date="2026-04-01",
        end_date="2026-04-30",
        dates=["2026-04-01"],
        history=["【2026-03 月报】主线X：继续推进"],
    )
    user_text = captured["messages"][-1]["content"]
    assert "主线X" in user_text
    assert "延续" in user_text
