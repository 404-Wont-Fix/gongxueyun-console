"""Login mode behaviour: android / web / token.

The three modes must stay distinguishable because they have different side
effects on the 工学云 account:

* ``android`` — the app shape; a new login evicts the phone session;
* ``web``    — the web console shape (six fields, ``slider-`` uuid);
* ``token``  — never logs in at all (keepLogin style), so nothing is evicted.
"""

from __future__ import annotations

import json

import pytest

from app.gxy.client import SessionState
from app.gxy.errors import GxyError
from app.security import decrypt_secret, encrypt_secret
from app.services.runtime import LoginRequired, apply_manual_session, login_account, login_mode

SESSION = {"token": "tok-9", "userId": "u-9", "roleKey": "student", "userType": "student"}


class StubClient:
    """Only ``session`` is used; any login() call is a test failure."""

    session = SessionState()

    def login(self, *args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("token 模式不得调用登录接口")


def _seed(db, account, *, mode: str, manual: str = "") -> None:
    account.login_mode = mode
    account.manual_session_enc = manual
    db.add(account)
    db.commit()


def test_token_mode_restores_pasted_session_without_logging_in(db, account):
    _seed(db, account, mode="token", manual=encrypt_secret(json.dumps(SESSION)))
    client = StubClient()

    user = login_account(db, account, client)

    assert user.user_id == "u-9"
    assert user.token == "tok-9"
    assert client.session.token == "tok-9"
    # 会话已落库（Fernet 每次密文不同，只比内容）
    assert json.loads(decrypt_secret(account.session_enc)) == SESSION


def test_token_mode_without_token_fails_loudly(db, account):
    _seed(db, account, mode="token")
    with pytest.raises(LoginRequired):
        login_account(db, account, StubClient())


def test_token_mode_with_undecryptable_session_fails_loudly(db, account):
    _seed(db, account, mode="token", manual="enc$not-a-fernet-token")
    with pytest.raises(LoginRequired):
        apply_manual_session(db, account, StubClient())


def test_token_mode_with_incomplete_session_fails_loudly(db, account):
    _seed(db, account, mode="token", manual=encrypt_secret(json.dumps({"token": "only-token"})))
    with pytest.raises(LoginRequired):
        apply_manual_session(db, account, StubClient())


def test_login_required_is_a_catchable_gxy_error():
    assert issubclass(LoginRequired, GxyError)


def test_login_mode_falls_back_to_android(account):
    account.login_mode = "weird"
    assert login_mode(account) == "android"
    account.login_mode = " WEB "
    assert login_mode(account) == "web"
    account.login_mode = ""
    assert login_mode(account) == "android"
