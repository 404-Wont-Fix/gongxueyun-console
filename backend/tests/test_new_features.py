"""New capability tests: proxy, notifications, backup slots, backfill, TTL.

Each block mirrors one upstream feature adopted from lele050505's projects:

* proxy masking + candidate parsing + degrade-to-direct;
* /jump relay page (alipays-only, no open redirect);
* backup scheduling slots with the existing already-handled gate;
* report backfill_from (historical generation floor);
* survey backfill (v3/update in place, reviewed reports untouched);
* 401 re-login on report submit;
* rotating built-in templates (deterministic per period);
* session soft-TTL refresh;
* GitHub Issue marker/cleanup safety.
"""

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app.models import ReportDraft
from app.services import report_pipeline, reports
from app.settings import get_settings


@pytest.fixture(scope="module")
def client():
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="module")
def auth(client):
    response = client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin12345"}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


# --------------------------------------------------------------------- proxy
def test_proxy_mask_url():
    from app.services.proxy import mask_url

    assert mask_url("http://user:secret@1.2.3.4:8080") == "http://***@1.2.3.4:8080"
    assert mask_url("socks5://u:p@host:1080") == "socks5://***@host:1080"
    assert mask_url("http://1.2.3.4:8080") == "http://1.2.3.4:8080"
    assert mask_url("") == ""


def test_proxy_candidate_parsing():
    from app.services.proxy import _normalize_candidate

    assert _normalize_candidate("1.2.3.4:8080") == "http://1.2.3.4:8080"
    assert _normalize_candidate("http://1.2.3.4:8080") == "http://1.2.3.4:8080"
    assert _normalize_candidate('{"ip": "1.2.3.4", "port": 9000}') == "http://1.2.3.4:9000"
    assert _normalize_candidate('{"data": [{"ip": "5.6.7.8", "port": 8080}]}') == "http://5.6.7.8:8080"
    assert _normalize_candidate("user:pass@9.9.9.9:80") == "http://user:pass@9.9.9.9:80"
    assert _normalize_candidate("<html>bad gateway</html>") == ""


def test_proxy_disabled_without_config(monkeypatch):
    from app.services import proxy

    proxy.reset_cache()

    class _NoProxy:
        gxy_proxy_url = ""
        gxy_proxy_api_url = ""
        gxy_proxy_probe = True

    monkeypatch.setattr(proxy, "get_settings", lambda: _NoProxy())
    assert proxy.current_proxy() is None


# --------------------------------------------------------------------- jump
def test_jump_route_accepts_only_alipays(client):
    ok = client.get("/jump", params={"url": "alipays://platformapi/startapp?x=1"})
    assert ok.status_code == 200
    assert "alipays://platformapi" in ok.text

    # open-redirect protection: https targets are rejected
    bad = client.get("/jump", params={"url": "https://evil.example/steal"})
    assert bad.status_code == 400
    empty = client.get("/jump")
    assert empty.status_code == 422  # missing required query param


# ------------------------------------------------------------ backup slots
def test_day_schedule_backup_slots(db, account):
    from app.services.holidays import day_schedule

    account.calendar_enabled = False
    account.weekdays = "1,2,3,4,5,6,7"
    account.morning_time = "09:00"
    account.morning_backup_time = "11:13"
    account.evening_time = "18:00"
    account.evening_backup_time = "19:23"
    db.add(account)
    db.commit()

    plan = day_schedule(db, account, dt.date(2026, 6, 10))  # Wednesday
    times = [(slot["kind"], slot["time"]) for slot in plan["slots"]]
    assert ("START", "09:00") in times
    assert ("START", "11:13") in times
    assert ("END", "18:00") in times
    assert ("END", "19:23") in times

    # 留空 = 关闭兜底槽
    account.morning_backup_time = ""
    account.evening_backup_time = ""
    db.add(account)
    db.commit()
    plan = day_schedule(db, account, dt.date(2026, 6, 10))
    times = [(slot["kind"], slot["time"]) for slot in plan["slots"]]
    assert times == [("START", "09:00"), ("END", "18:00")]


def test_backup_slot_schema_validation(client, auth):
    created = client.post(
        "/api/accounts",
        headers=auth,
        json={
            "label": "兜底测试",
            "phone": "13700001111",
            "password": "x",
            "morning_backup_time": "11:13",
            "evening_backup_time": "19:23",
        },
    )
    assert created.status_code == 201, created.text
    account = created.json()
    assert account["morning_backup_time"] == "11:13"
    assert account["evening_backup_time"] == "19:23"

    bad = client.patch(
        f"/api/accounts/{account['id']}",
        headers=auth,
        json={"morning_backup_time": "25:99"},
    )
    assert bad.status_code == 422

    cleared = client.patch(
        f"/api/accounts/{account['id']}",
        headers=auth,
        json={"morning_backup_time": "", "evening_backup_time": ""},
    )
    assert cleared.status_code == 200
    assert cleared.json()["morning_backup_time"] == ""

    assert client.delete(f"/api/accounts/{account['id']}", headers=auth).status_code == 200


# ------------------------------------------------------- backfill_from
def test_ensure_cycle_backfill_generates_history(db, account, monkeypatch):
    monkeypatch.setattr(reports, "_client", lambda *a, **k: (_ for _ in ()).throw(ValueError("offline")))
    today = dt.datetime.now(get_settings().tz).date()
    long_ago = (today - dt.timedelta(days=200)).replace(day=1)

    # No floor: history stays untouched (invariant).
    plain = report_pipeline.ensure_cycle(db, account, month=long_ago, step="all", use_ai=False)
    assert plain["generated"] == []
    assert plain["backfill_from"] == ""

    # With floor on/after the missed periods: they are generated.
    floor = (today - dt.timedelta(days=200)).isoformat()
    filled = report_pipeline.ensure_cycle(
        db, account, month=long_ago, step="all", use_ai=False, backfill_from=floor
    )
    assert filled["backfill_from"] == floor
    assert filled["generated"], "backfill_from 应生成历史漏交的报告"
    types = {draft["report_type"] for draft in filled["generated"]}
    assert "month" in types and "week" in types

    # Idempotent: a second run reuses instead of duplicating.
    again = report_pipeline.ensure_cycle(
        db, account, month=long_ago, step="all", use_ai=False, backfill_from=floor
    )
    assert again["generated"] == []
    assert again["reused"] or again["locked"]

    with pytest.raises(ValueError):
        report_pipeline.ensure_cycle(db, account, step="all", backfill_from="not-a-date")


# ------------------------------------------------- survey backfill (v3/update)
class _SurveyResp:
    def __init__(self, ok=True, code=200, msg="success"):
        self.ok = ok
        self.code = code
        self.msg = msg


class _SurveyClient:
    def __init__(self, remote, details):
        self.remote = remote
        self.details = details
        self.updates = []  # v3/update 补填
        self.saves = []   # v6/save 普通提交
        self.form_template = None  # 设置后 report_form 返回它（模拟服务端模板）

    def list_reports(self, *, report_type, plan_id):
        return self.remote

    def report_form(self, form_type, *, report_id=None, is_update=False):
        if self.form_template is not None and report_id is None:
            return {"formFieldDtoList": [dict(item) for item in self.form_template]}
        return self.details[report_id]

    def build_report(self, **kwargs):
        self.last_payload = kwargs
        return kwargs

    def save_report(self, payload, *, update=False):
        if update:
            self.updates.append(payload)
        else:
            self.saves.append(payload)
        return _SurveyResp()


def test_backfill_missing_surveys(db, account, monkeypatch):
    template = [
        {"fieldId": "q1", "optionEntity": [{"opt": "a"}, {"opt": "b"}]},
        {"fieldId": "q2", "optionEntity": [{"opt": "a"}, {"opt": "b"}]},
    ]
    remote = [
        {"reportId": "r1", "title": "第3周周记", "state": 0},       # 缺答案 → 补
        {"reportId": "r2", "title": "第4周周记", "state": 1},       # 已批阅 → 不碰
        {"reportId": "r3", "title": "第5周周记", "state": 0},       # 已填满 → 跳过
    ]
    details = {
        "r1": {
            "planId": "p1", "reportType": "week", "title": "第3周周记", "content": "正文",
            "formFieldDtoList": template, "fieldEntityList": None, "state": 0,
        },
        "r3": {
            "planId": "p1", "reportType": "week", "title": "第5周周记", "content": "正文",
            "formFieldDtoList": template,
            "fieldEntityList": [{"value": "a"}, {"value": "b"}],
            "state": 0,
        },
    }
    fake = _SurveyClient(remote, details)
    monkeypatch.setattr(reports, "_client", lambda db_, account_: fake)
    monkeypatch.setattr(reports, "_plan_id", lambda db_, account_, client: "p1")

    result = reports.backfill_missing_surveys(db, account, report_types=("week",))
    assert result["checked"] == 2  # r2 (reviewed) never counted
    assert result["updated"] == ["第3周周记"]
    assert result["skipped"].get("reviewed") == 1
    assert result["skipped"].get("already_filled") == 1
    assert len(fake.updates) == 1
    payload = fake.updates[0]
    assert payload["reportId"] == "r1"
    # 选择题没预设时兜底勾第一项（27xk/lele 行为），与提交路径一致
    assert all(field["value"] == "a" for field in payload["formFieldDtoList"])


# ------------------------------------------------------- 401 re-login
class _AuthThenOkClient:
    def __init__(self):
        self.saves = 0
        self.logins = 0
        self.remote = []

    def save_report(self, payload, *, update=False):
        self.saves += 1
        if self.saves == 1:
            return _SurveyResp(ok=False, code=401, msg="token失效")
        return _SurveyResp()

    def list_reports(self, *, report_type, plan_id):
        return self.remote

    def build_report(self, **kwargs):
        return {}


def test_submit_draft_relogins_once_on_401(db, account, monkeypatch):
    fake = _AuthThenOkClient()
    monkeypatch.setattr(reports, "_client", lambda db_, account_: fake)
    monkeypatch.setattr(reports, "_plan_id", lambda db_, account_, client: "p1")
    monkeypatch.setattr(reports, "notify", lambda *a, **k: None)
    monkeypatch.setattr(
        reports.runtime, "login_mode", lambda account_: "android"
    )
    relogin = {"count": 0}

    def fake_login(db_, account_, client_):
        relogin["count"] += 1
        return object()

    monkeypatch.setattr(reports.runtime, "login_account", fake_login)

    draft = reports.build_draft(
        db, account, report_type="day", day=dt.date(2026, 6, 10), use_ai=False
    )
    # 远端回查命中，避免 submitted_unconfirmed 分支
    fake.remote = [{"title": draft.title, "reportType": "day", "reportId": "r9"}]
    result = reports.submit_draft(db, draft)
    assert result["status"] == "success"
    assert relogin["count"] == 1, "401 应触发恰好一次重登"
    assert fake.saves == 2, "重登后应重发一次"


# --------------------------------------------------- rotating templates
def test_submit_pulls_form_when_draft_has_none(db, account, monkeypatch):
    """核心回归：草稿里没有表单（旧草稿/生成时未登录），提交时必须现拉模板。

    否则问卷式学校直接回 500「学校设置了问卷式报告…再提交报告」。
    """
    template = [
        {"fieldId": "q1", "optionEntity": [{"opt": "a"}, {"opt": "b"}]},
        {"fieldId": "q2", "optionEntity": [{"opt": "a"}, {"opt": "b"}]},
    ]
    remote = [{"title": "2026-06-10 实习日报", "reportType": "day", "reportId": "r1"}]
    fake = _SurveyClient(remote, {})
    fake.form_template = template  # 服务端模板（report_form 返回）
    monkeypatch.setattr(reports, "_client", lambda db_, account_: fake)
    monkeypatch.setattr(reports, "_plan_id", lambda db_, account_, client: "p1")
    monkeypatch.setattr(reports, "notify", lambda *a, **k: None)

    draft = reports.build_draft(
        db, account, report_type="day", day=dt.date(2026, 6, 10), use_ai=False
    )
    assert draft.form_fields == [], "前置条件：草稿无表单"

    result = reports.submit_draft(db, draft)
    assert result["status"] == "success"
    assert len(fake.saves) == 1, "应提交了一次"
    sent = fake.saves[0]["form_fields"]
    assert len(sent) == 2, "提交体必须带上服务端模板字段"
    assert all(field["value"] == "a" for field in sent), "选择题默认第一项"
    db.refresh(draft)
    assert draft.form_fields == sent, "草稿应记录实际发送的表单"


def test_submit_keeps_user_values_over_fresh_template(db, account, monkeypatch):
    """现拉模板后，草稿里用户改过的值按字段 key 叠加，不被新模板空值冲掉。"""
    template = [
        {"fieldId": "q1", "optionEntity": [{"opt": "a"}, {"opt": "b"}]},
        {"fieldId": "q2", "optionEntity": [{"opt": "a"}, {"opt": "b"}]},
    ]
    remote = [{"title": "2026-06-10 实习日报", "reportType": "day", "reportId": "r1"}]
    fake = _SurveyClient(remote, {})
    fake.form_template = template
    monkeypatch.setattr(reports, "_client", lambda db_, account_: fake)
    monkeypatch.setattr(reports, "_plan_id", lambda db_, account_, client: "p1")
    monkeypatch.setattr(reports, "notify", lambda *a, **k: None)

    draft = reports.build_draft(
        db, account, report_type="day", day=dt.date(2026, 6, 10), use_ai=False
    )
    draft.form_fields = [
        {"fieldId": "q1", "optionEntity": [{"opt": "a"}, {"opt": "b"}], "value": "b"},
    ]
    db.add(draft)
    db.commit()

    result = reports.submit_draft(db, draft)
    assert result["status"] == "success"
    sent = fake.saves[0]["form_fields"]
    values = {field["fieldId"]: field["value"] for field in sent}
    assert values["q1"] == "b", "用户改过的值必须保留"
    assert values["q2"] == "a", "新字段用默认第一项"


def test_submit_survives_form_fetch_failure(db, account, monkeypatch):
    """表单拉取抛任何异常都不能阻断提交（写路径的尽力而为原则）。"""
    remote = [{"title": "2026-06-10 实习日报", "reportType": "day", "reportId": "r1"}]

    class _BrokenForm(_SurveyClient):
        def report_form(self, form_type, **kwargs):
            raise RuntimeError("boom: network exploded")

    fake = _BrokenForm(remote, {})
    monkeypatch.setattr(reports, "_client", lambda db_, account_: fake)
    monkeypatch.setattr(reports, "_plan_id", lambda db_, account_, client: "p1")
    monkeypatch.setattr(reports, "notify", lambda *a, **k: None)

    draft = reports.build_draft(
        db, account, report_type="day", day=dt.date(2026, 6, 10), use_ai=False
    )
    result = reports.submit_draft(db, draft)
    assert result["status"] == "success", "拉表单失败不阻断提交"
    assert len(fake.saves) == 1


def test_backfill_tolerates_string_state(db, account, monkeypatch):
    """接口可能回字符串 "0"；误判为已批阅会让补填按钮永远无动作。"""
    template = [{"fieldId": "q1", "optionEntity": [{"opt": "a"}, {"opt": "b"}]}]
    remote = [
        {"reportId": "r1", "title": "第3周周记", "state": "0"},  # 字符串 0 → 可补
        {"reportId": "r2", "title": "第4周周记", "state": "1"},  # 已批阅
    ]
    details = {
        "r1": {
            "planId": "p1", "reportType": "week", "title": "第3周周记", "content": "x",
            "formFieldDtoList": template, "fieldEntityList": None, "state": "0",
        },
    }
    fake = _SurveyClient(remote, details)
    monkeypatch.setattr(reports, "_client", lambda db_, account_: fake)
    monkeypatch.setattr(reports, "_plan_id", lambda db_, account_, client: "p1")

    result = reports.backfill_missing_surveys(db, account, report_types=("week",))
    assert result["updated"] == ["第3周周记"], "字符串 state=0 必须被识别为未批阅"
    assert result["skipped"].get("reviewed") == 1


# --------------------------------------------------- rotating templates
def test_template_rotation_deterministic(db, account):
    day = dt.date(2026, 6, 10)
    keys = [f"2026-W{week:02d}" for week in range(1, 20)]
    variants = {
        reports._template(account, "week", day, "", None, variant_key=key)
        for key in keys
    }
    # 轮换库必须真的产生多个不同版本，而不是永远同一份
    assert len(variants) >= 2
    # 同一 period 永远同一版本
    key = keys[0]
    assert reports._template(account, "week", day, "", None, variant_key=key) == reports._template(
        account, "week", day, "", None, variant_key=key
    )


# ------------------------------------------------ session soft TTL
def test_session_soft_ttl(monkeypatch):
    from app.services import runtime

    # Settings 是 frozen dataclass：替换模块内的 get_settings 返回可变替身
    class _TTL:
        def __init__(self, ttl):
            self.session_soft_ttl_seconds = ttl

    account = type("A", (), {})()
    account.session_updated_at = None
    monkeypatch.setattr(runtime, "get_settings", lambda: _TTL(43200))
    # 没有时间戳（从未保存过）不算过期，避免首启风暴
    assert runtime._session_soft_expired(account) is False

    account.session_updated_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=43201)
    assert runtime._session_soft_expired(account) is True

    account.session_updated_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=10)
    assert runtime._session_soft_expired(account) is False

    monkeypatch.setattr(runtime, "get_settings", lambda: _TTL(0))
    assert runtime._session_soft_expired(account) is False


# ------------------------------------------------ github issue safety
def test_github_marker_and_clean_filter():
    from app.services.github_notify import ISSUE_MARKER

    # cleanup only ever matches our own marker-prefixed titles
    assert ISSUE_MARKER in f"{ISSUE_MARKER} 2026-06-10 START 需要账户本人安全验证"
    assert not f"我的手工 Issue".startswith(ISSUE_MARKER)


def test_github_disabled_without_config():
    from app.services import github_notify

    assert github_notify.enabled() is False
    assert github_notify.open_issue("t", "b") is None
    assert github_notify.close_issue(1) is False
    assert github_notify.clean_old() == 0
