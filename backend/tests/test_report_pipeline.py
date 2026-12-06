"""Generate pipeline + upload queue: the report closed loop.

Covers the invariants the product relies on:
* period keys and due-at rules (day / week / month, incl. last working day);
* the month → week → day cascade is idempotent and never touches submitted rows;
* generation assigns sequential 第N周 labels across a bulk run;
* the upload queue windows (due window + downtime catch-up, no history storm);
* manual mode reminds once, auto mode submits;
* submission is only "success" after the remote list confirms it.
"""

import datetime as dt

import pytest

from app.models import ReportDraft
from app.services import report_pipeline, reports
from app.settings import get_settings


class _Resp:
    ok = True
    code = "200"
    msg = "ok"


class _FakeClient:
    def __init__(self, remote):
        self.remote = remote

    def list_reports(self, *, report_type, plan_id):
        return self.remote

    def build_report(self, **kwargs):
        return {}

    def save_report(self, payload):
        return _Resp()


def _patch_remote(monkeypatch, remote):
    monkeypatch.setattr(reports, "_client", lambda db, account: _FakeClient(remote))
    monkeypatch.setattr(reports, "_plan_id", lambda db, account, client: "p1")
    monkeypatch.setattr(reports, "notify", lambda *args, **kwargs: None)


def test_period_keys():
    day = dt.date(2026, 6, 12)  # a Friday
    assert reports.period_key_for("day", day) == "2026-06-12"
    assert reports.period_key_for("week", day) == "2026-W24"
    assert reports.period_key_for("month", day) == "2026-06"


def test_due_at_rules(db, account):
    account.weekdays = "1,2,3,4,5"
    account.calendar_enabled = False  # weekly pattern only, deterministic
    account.report_time = "18:30"
    account.report_week_day = "auto"
    account.report_week_time = "17:30"
    account.report_month_day = "auto"
    account.report_month_time = "17:30"
    db.add(account)
    db.commit()
    tz = get_settings().tz

    day_due = reports.due_at_for(db, account, "day", dt.date(2026, 6, 12))
    assert day_due.astimezone(tz).strftime("%Y-%m-%d %H:%M") == "2026-06-12 18:30"

    # Fri 2026-06-12 is the last Mon-Fri day of that week.
    week_due = reports.due_at_for(db, account, "week", dt.date(2026, 6, 12))
    assert week_due.astimezone(tz).strftime("%Y-%m-%d %H:%M") == "2026-06-12 17:30"

    # Tue 2026-06-30 is the last working day of June 2026.
    month_due = reports.due_at_for(db, account, "month", dt.date(2026, 6, 12))
    assert month_due.astimezone(tz).strftime("%Y-%m-%d %H:%M") == "2026-06-30 17:30"

    account.report_month_day = "15"
    db.add(account)
    db.commit()
    assert reports.due_at_for(db, account, "month", dt.date(2026, 6, 12)).astimezone(tz).day == 15

    account.report_week_day = "7"
    db.add(account)
    db.commit()
    assert reports.due_at_for(db, account, "week", dt.date(2026, 6, 12)).astimezone(tz).day == 14


def test_ensure_cycle_generates_then_idempotent(db, account):
    account.weekdays = "1,2,3,4,5,6,7"
    db.add(account)
    db.commit()

    first = report_pipeline.ensure_cycle(db, account, use_ai=False)
    assert first["plan"]["created"] is True
    kinds = {item["report_type"] for item in first["generated"]}
    assert "month" in kinds
    assert "day" in kinds
    assert all(item["period_key"] and item["due_at"] for item in first["generated"])

    second = report_pipeline.ensure_cycle(db, account, use_ai=False)
    assert second["generated"] == []
    assert second["reused"]
    assert second["plan"]["created"] is False

    # Submitted rows are locked: never regenerated.
    month_draft = next(item for item in first["generated"] if item["report_type"] == "month")
    row = db.get(ReportDraft, month_draft["id"])
    row.status = "submitted"
    db.add(row)
    db.commit()
    third = report_pipeline.ensure_cycle(db, account, use_ai=False, force=True)
    assert any(item["report_type"] == "month" for item in third["locked"])
    assert not any(item["report_type"] == "month" for item in third["generated"] + third["reused"])


def test_build_draft_reuses_period_and_locks_submitted(db, account):
    today = dt.datetime.now(get_settings().tz).date()
    draft1 = reports.build_draft(db, account, report_type="day", day=today, use_ai=False)
    draft2 = reports.build_draft(db, account, report_type="day", day=today, use_ai=False)
    assert draft1.id == draft2.id
    assert draft1.period_key == today.isoformat()
    assert draft1.due_at is not None

    draft1.status = "submitted"
    db.add(draft1)
    db.commit()
    with pytest.raises(ValueError):
        reports.build_draft(db, account, report_type="day", day=today, use_ai=False)


def test_week_labels_sequential_across_bulk_generation(db, account):
    d1 = reports.build_draft(db, account, report_type="week", day=dt.date(2026, 3, 2), use_ai=False)
    d2 = reports.build_draft(db, account, report_type="week", day=dt.date(2026, 3, 9), use_ai=False)
    assert d1.weeks == "第1周"
    assert d2.weeks == "第2周"
    assert d1.period_key == "2026-W10"
    assert d2.period_key == "2026-W11"


def test_due_queue_windows(db, account):
    now = dt.datetime.now(dt.timezone.utc)

    def add(key: str, age_minutes: float, attempts: int = 0, auto: bool = True) -> None:
        db.add(
            ReportDraft(
                account_id=account.id,
                report_type="day",
                title=key,
                content="x",
                period_key=key,
                status="draft",
                auto_upload=auto,
                upload_attempts=attempts,
                due_at=now - dt.timedelta(minutes=age_minutes),
            )
        )

    add("2026-01-01", 10)  # inside the due window
    add("2026-01-02", 180)  # missed the window: catch-up, never attempted
    add("2026-01-03", 180, attempts=1)  # missed and already attempted: no storm
    add("2026-01-04", 60 * 30)  # ancient history: never auto
    add("2026-01-05", -60)  # future
    add("2026-01-06", 10, auto=False)  # opted out
    db.commit()

    keys = {draft.period_key for draft in reports.due_queue(db, account, now)}
    assert keys == {"2026-01-01", "2026-01-02"}


def test_manual_mode_reminds_once(db, account, monkeypatch):
    account.report_mode = "manual"
    db.add(account)
    db.commit()
    sent = []
    monkeypatch.setattr(reports, "notify", lambda *args, **kwargs: sent.append(args))

    now = dt.datetime.now(dt.timezone.utc)
    db.add(
        ReportDraft(
            account_id=account.id,
            report_type="day",
            title="今日日报",
            content="x",
            period_key="2026-02-02",
            status="draft",
            due_at=now - dt.timedelta(minutes=5),
        )
    )
    db.commit()

    out1 = reports.run_due_queue(db, account, now)
    out2 = reports.run_due_queue(db, account, now)
    assert out1["mode"] == "manual"
    assert [item["status"] for item in out1["results"]] == ["reminder"]
    assert [item["status"] for item in out2["results"]] == ["reminder"]
    assert len(sent) == 1  # one reminder per queue entry, no nagging


def test_upload_now_targets_current_and_overdue(db, account, monkeypatch):
    tz = get_settings().tz
    today = dt.datetime.now(tz).date()
    for delta in (-1, 0, 1):
        reports.build_draft(db, account, report_type="day", day=today + dt.timedelta(days=delta), use_ai=False)

    calls = []

    def fake_submit(db_, draft, trigger="manual"):
        calls.append(draft.period_key)
        return {"status": "success", "draft": reports.draft_view(draft)}

    monkeypatch.setattr(reports, "submit_draft", fake_submit)
    reports.upload_now(db, account, ["day"], include_overdue=True)
    assert sorted(calls) == sorted([(today - dt.timedelta(days=1)).isoformat(), today.isoformat()])


def test_submit_confirms_via_remote_list(db, account, monkeypatch):
    today = dt.datetime.now(get_settings().tz).date()
    draft = reports.build_draft(db, account, report_type="day", day=today, use_ai=False)
    _patch_remote(monkeypatch, [{"title": draft.title, "reportType": "day", "reportId": "r1"}])

    result = reports.submit_draft(db, draft)
    assert result["status"] == "success"
    db.refresh(draft)
    assert draft.status == "submitted"
    assert draft.remote_report_id == "r1"
    assert draft.upload_attempts == 1


def test_submit_unconfirmed_is_failure_not_pending(db, account, monkeypatch):
    today = dt.datetime.now(get_settings().tz).date()
    draft = reports.build_draft(db, account, report_type="day", day=today, use_ai=False)
    _patch_remote(monkeypatch, [])  # remote list never confirms the write

    result = reports.submit_draft(db, draft)
    assert result["status"] == "submitted_unconfirmed"
    db.refresh(draft)
    # The queue must not keep it pending for another blind write.
    assert draft.status == "failed"
    assert reports.pending_drafts(db, account, ["day"]) == []


# ------------------------------------------------------- school form presets


class _FormFakeClient(_FakeClient):
    """Fake client that serves a questionnaire template."""

    def __init__(self, remote, form_fields=None):
        super().__init__(remote)
        self.form_fields = form_fields or []

    def report_form(self, form_type, **kwargs):
        return {"formFieldDtoList": [dict(item) for item in self.form_fields]}


def test_form_field_key_and_options():
    field = {
        "fieldId": "f1",
        "optionEntity": [
            {"opt": "a", "optValue": "是"},
            {"opt": "b", "optValue": "否"},
        ],
    }
    assert reports.form_field_key(field) == "f1"
    assert reports.form_field_options(field) == [
        {"value": "a", "label": "是"},
        {"value": "b", "label": "否"},
    ]
    # optionJson string fallback (APK keeps both forms)
    assert reports.form_field_options({"optionJson": '[{"opt": "x", "optValue": "X"}]'}) == [
        {"value": "x", "label": "X"}
    ]
    assert reports.form_field_options({"fieldName": "文本题"}) == []
    assert reports.form_field_key({"title": "标题"}) == "标题"


def test_fill_form_values_preset_then_first_option():
    fields = [
        {"fieldId": "q1", "optionEntity": [{"opt": "a"}, {"opt": "b"}], "value": ""},
        {"fieldId": "q2", "optionEntity": [{"opt": "a"}, {"opt": "b"}], "value": ""},
        {"fieldId": "q3", "value": ""},  # text field, no preset -> stays empty
    ]
    filled = reports.fill_form_values(fields, {"q2": "b"})
    assert filled[0]["value"] == "a"  # choice without preset: first option
    assert filled[1]["value"] == "b"  # preset wins
    assert filled[2]["value"] == ""  # text without preset: left for the user
    # Existing answers are never overwritten.
    assert reports.fill_form_values([{"fieldId": "q1", "value": "c"}], {"q1": "a"})[0]["value"] == "c"


def test_form_preset_roundtrip(db, account):
    assert reports.form_preset_map(db, account) == {}
    saved = reports.save_form_preset(db, account, "day", {"q1": "b", "q2": "  ", "q3": "文本"})
    assert saved == {"q1": "b", "q3": "文本"}  # blank answers dropped
    assert reports.form_preset_map(db, account) == {"day": {"q1": "b", "q3": "文本"}}
    # upsert, not duplicate
    reports.save_form_preset(db, account, "day", {"q1": "a"})
    assert reports.form_preset_map(db, account) == {"day": {"q1": "a"}}
    with pytest.raises(ValueError):
        reports.save_form_preset(db, account, "yearly", {})


def test_probe_form_template_merges_preset(db, account, monkeypatch):
    account.session_enc = "session"
    db.add(account)
    db.commit()
    reports.save_form_preset(db, account, "day", {"q1": "b"})
    template = [
        {"fieldId": "q1", "optionEntity": [{"opt": "a"}, {"opt": "b"}]},
        {"fieldId": "q2", "optionEntity": [{"opt": "a"}, {"opt": "b"}]},
    ]
    monkeypatch.setattr(
        reports, "_client", lambda db_, account_: _FormFakeClient([], template)
    )
    probe = reports.probe_form_template(db, account, "day")
    assert probe["has_form"] is True
    assert probe["fields"][0]["value"] == "b"  # preset applied
    assert "value" not in probe["fields"][1] or not probe["fields"][1].get("value")
    assert probe["options"]["q1"][0] == {"value": "a", "label": "a"}
    assert probe["preset"] == {"q1": "b"}


def test_probe_form_template_requires_session(db, account):
    with pytest.raises(ValueError):
        reports.probe_form_template(db, account, "day")
    with pytest.raises(ValueError):
        reports.probe_form_template(db, account, "bogus")


def test_submit_sends_preset_filled_form(db, account, monkeypatch):
    today = dt.datetime.now(get_settings().tz).date()
    reports.save_form_preset(db, account, "day", {"q1": "b"})
    draft = reports.build_draft(db, account, report_type="day", day=today, use_ai=False)
    # Simulate an old draft generated before the form was fetched.
    draft.form_fields = [
        {"fieldId": "q1", "optionEntity": [{"opt": "a"}, {"opt": "b"}], "value": ""},
        {"fieldId": "q2", "optionEntity": [{"opt": "a"}, {"opt": "b"}], "value": ""},
    ]
    db.add(draft)
    db.commit()

    captured = {}

    class _Capture(_FormFakeClient):
        def build_report(self, **kwargs):
            captured.update(kwargs)
            return {}

    _patch_client = _Capture([{"title": draft.title, "reportType": "day", "reportId": "r1"}])
    monkeypatch.setattr(reports, "_client", lambda db_, account_: _patch_client)
    monkeypatch.setattr(reports, "_plan_id", lambda db_, account_, client: "p1")
    monkeypatch.setattr(reports, "notify", lambda *args, **kwargs: None)

    result = reports.submit_draft(db, draft)
    assert result["status"] == "success"
    sent = captured["form_fields"]
    assert sent[0]["value"] == "b"  # preset applied at submit time
    assert sent[1]["value"] == "a"  # choice default at submit time
    db.refresh(draft)
    assert draft.form_fields == sent  # record of what was actually sent
