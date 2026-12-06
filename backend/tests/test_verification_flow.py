"""Verification session lifecycle: nothing closes or disappears by accident.

Two bugs these tests pin down (both reported from real usage):

1. a 304 task used to be auto-confirmed within ~30 s because ``confirm_record``
   matched *any* record for the same day+kind — e.g. a 10:23 attempt matched the
   10:29 record punched from the phone — so the task vanished before the person
   could scan the Alipay QR;
2. the execution log stayed "待验证" forever even after the record was confirmed,
   i.e. there was no "验证通过" entry anywhere.
"""

from __future__ import annotations

import datetime as dt
import json

from app.gxy.captcha import CaptchaSolver
from app.gxy.client import GxyClient, GxyResponse, SessionState
from app.models import Execution, VerificationSession
from app.services import clockin, runtime, verifications

DAY = "2026-03-02"
WHEN = dt.datetime(2026, 3, 2, 8, 30, 0)
BOUNDARY = "2026-03-02 08:30:00"


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


class FakeHTTP:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def post(self, url, *, json, headers, timeout):
        self.calls.append({"url": url, "body": json, "headers": dict(headers)})
        return FakeResponse(self.responses.pop(0))


class StubCaptcha(CaptchaSolver):
    def solve_slider(self, jigsaw_b64: str, background_b64: str) -> str:
        return '{"x":100.0,"y":5}'


def _client(responses):
    http = FakeHTTP(responses)
    client = GxyClient(
        session=SessionState(token="tok", user_id="u-1", role_key="student", user_type="student"),
        captcha=StubCaptcha(),
        http=http,
    )
    return client, http


def _patch_client(monkeypatch, client):
    monkeypatch.setattr(runtime, "build_client", lambda account: client)


def _record(attendance_id: str, stamp: str, kind: str = "START") -> dict:
    return {"attendanceId": attendance_id, "attendenceTime": stamp, "type": kind}


def _start_session(db, account, monkeypatch, responses):
    client, http = _client(responses)
    _patch_client(monkeypatch, client)
    result = clockin.submit_clock_in(db, account, "START", when=WHEN)
    assert result.status == clockin.VERIFICATION
    return result, client, http


def test_check_does_not_close_on_an_older_record(db, account, monkeypatch):
    """10:23 的任务不能被 10:29 的（别人的）记录自动确认掉。"""
    result, client, _ = _start_session(
        db,
        account,
        monkeypatch,
        [
            {"code": 200, "msg": "304", "data": "请完成人脸认证识别打卡"},
            {"code": 200, "data": {"registerUrl": "alipays://platformapi/x", "outRegisterNo": "REG-1"}},
            # check()：queryAxdj 说"还没验证"，listSynchro 里只有一条更早的同名卡
            {"code": 200, "data": False},
            {"code": 200, "data": [_record("old-1", "2026-03-02 07:00:00")]},
        ],
    )
    row = db.get(VerificationSession, result.session_id)

    view = verifications.check(db, row)

    assert view["is_open"] is True
    assert view["state"] == "awaiting_verification"
    assert row.resume_state == "record_seen_unconfirmed"
    assert row.server_time == "2026-03-02 07:00:00"  # 告诉操作者"这时段已有记录"
    execution = db.get(Execution, result.execution_id)
    assert execution.status == clockin.VERIFICATION  # 不能悄悄改成别的


def test_check_closes_only_on_this_attempts_attendance_id(db, account, monkeypatch):
    """响应给了 attendanceId 时，只有同 id 的记录才算本次成功。"""
    result, client, _ = _start_session(
        db,
        account,
        monkeypatch,
        [
            {"code": 200, "msg": "304", "data": {"attendanceId": "a1"}},
            {"code": 200, "data": {"registerUrl": "alipays://platformapi/x", "outRegisterNo": "REG-1"}},
            {"code": 200, "data": False},
            {"code": 200, "data": [_record("a1", "2026-03-02 08:31:00")]},
        ],
    )
    row = db.get(VerificationSession, result.session_id)

    view = verifications.check(db, row)

    assert row.state == "record_confirmed"
    assert view["is_open"] is False
    execution = db.get(Execution, result.execution_id)
    assert execution.status == clockin.SUCCESS
    assert "验证通过" in execution.message  # 验证通过要有验证通过的记录


def test_check_ignores_a_record_with_a_different_attendance_id(db, account, monkeypatch):
    result, client, _ = _start_session(
        db,
        account,
        monkeypatch,
        [
            {"code": 200, "msg": "304", "data": {"attendanceId": "a1"}},
            {"code": 200, "data": {"registerUrl": "alipays://platformapi/x", "outRegisterNo": "REG-1"}},
            {"code": 200, "data": False},
            {"code": 200, "data": [_record("other-id", "2026-03-02 08:31:00")]},
        ],
    )
    row = db.get(VerificationSession, result.session_id)

    view = verifications.check(db, row)

    assert row.state == "awaiting_verification"
    assert view["is_open"] is True


def test_auto_resume_waits_for_explicit_confirmation(db, account, monkeypatch):
    """queryAxdj 回 200+null 不代表本人验证完成，调度器不得自动消耗唯一一次续提。"""
    result, client, http = _start_session(
        db,
        account,
        monkeypatch,
        [
            {"code": 200, "msg": "304", "data": {"attendanceId": "a1"}},
            {"code": 200, "data": {"registerUrl": "alipays://platformapi/x", "outRegisterNo": "REG-1"}},
        ],
    )
    row = db.get(VerificationSession, result.session_id)
    row.verification_confirmed = False
    db.add(row)
    db.commit()

    assert verifications.auto_resume_due(db) == 0
    row = db.get(VerificationSession, result.session_id)
    assert row.resume_attempted is False
    assert row.state == "awaiting_verification"


def test_closed_tasks_stay_visible(db, account, monkeypatch):
    result, client, _ = _start_session(
        db,
        account,
        monkeypatch,
        [
            {"code": 200, "msg": "304", "data": {"attendanceId": "a1"}},
            {"code": 200, "data": {"registerUrl": "alipays://platformapi/x", "outRegisterNo": "REG-1"}},
        ],
    )
    row = db.get(VerificationSession, result.session_id)

    view = verifications.dismiss(db, row)

    assert view["state"] == "cancelled"
    assert view["is_open"] is False
    items = verifications.list_sessions(db, account_ids=[account.id])
    assert any(item["id"] == result.session_id for item in items), "已结束的任务不能立刻从列表里消失"
    execution = db.get(Execution, result.execution_id)
    assert execution.status == "cancelled"
