"""
仿真服务的 DOM 契约（不需要浏览器）。

覆盖两条流程：
  注册  name→birthday→username→password→phone→code→welcome
  登录  identifier→password→welcome（供 core/verify.py 的校验器使用）

真实浏览器版本见 tools/e2e_mock.py；这里保证 CI 里也能验。
"""

from __future__ import annotations

import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar

import pytest

from tools.mock_signup import VALID_CODE, serve


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _client(base: str):
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(CookieJar()), _NoRedirect()
    )

    def get(path: str):
        try:
            r = opener.open(base + path)
            return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def post(path: str, data: dict):
        req = urllib.request.Request(base + path, data=urllib.parse.urlencode(data).encode())
        try:
            return opener.open(req).status
        except urllib.error.HTTPError as e:
            return e.code

    return get, post


@pytest.fixture()
def server():
    port = _free_port()
    srv = serve(port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.2)
    yield f"http://127.0.0.1:{port}"
    srv.shutdown()


def _register(get, post, username: str, password: str, phone: str = "5551234",
              submit_code: bool = True) -> None:
    get("/signup")
    post("/next", {"firstName": "Wei", "lastName": "Zhang"})
    get("/signup")
    post("/next", {"month": "5", "day": "12", "year": "1995", "gender": "2"})
    get("/signup")
    post("/next", {"username": username})
    get("/signup")
    post("/next", {"Passwd": password, "ConfirmPasswd": password})
    get("/signup")
    post("/next", {"phoneNumber": phone})
    if submit_code:
        get("/signup")
        post("/next", {"code": VALID_CODE})


# --------------------------------------------------------------------------
# 注册
# --------------------------------------------------------------------------
def test_full_walk_reaches_welcome(server):
    get, post = _client(server)

    code, body = get("/signup")
    assert code == 200 and 'name="firstName"' in body

    post("/next", {"firstName": "Wei", "lastName": "Zhang"})
    code, body = get("/signup")
    assert 'id="month"' in body and 'id="gender"' in body

    post("/next", {"month": "5", "day": "12", "year": "1995", "gender": "2"})
    code, body = get("/signup")
    assert 'name="username"' in body

    post("/next", {"username": "weizhang482"})
    code, body = get("/signup")
    assert 'name="Passwd"' in body and "ConfirmPasswd" in body

    post("/next", {"Passwd": "Xy9!aa", "ConfirmPasswd": "Xy9!aa"})
    code, body = get("/signup")
    assert 'name="phoneNumber"' in body

    post("/next", {"phoneNumber": "5551234"})
    code, body = get("/signup")
    assert 'name="code"' in body

    post("/next", {"code": VALID_CODE})
    code, _ = get("/signup")
    assert code == 303                       # 已完成，重定向到 /welcome

    code, body = get("/welcome")
    assert "weizhang482@gmail.com" in body
    assert "manage your Google Account" in body


def test_dirty_number_is_rejected(server):
    get, post = _client(server)
    _register(get, post, "dirtyuser", "Aa1!x", phone="15550009999", submit_code=False)

    # 脏号被拒后应停在 phone 步并带拒绝文案
    code, body = get("/signup")
    assert "used too many times" in body

    post("/next", {"phoneNumber": "15550001002"})
    code, body = get("/signup")
    assert 'name="code"' in body            # 换号后通过


def test_wrong_code_is_rejected(server):
    get, post = _client(server)
    get("/signup")
    post("/next", {"firstName": "A", "lastName": "B"})
    get("/signup")
    post("/next", {"month": "3", "day": "9", "year": "1990", "gender": "1"})
    get("/signup")
    post("/next", {"username": "codeuser"})
    get("/signup")
    post("/next", {"Passwd": "Aa1!", "ConfirmPasswd": "Aa1!"})
    get("/signup")
    post("/next", {"phoneNumber": "5551234"})
    get("/signup")

    post("/next", {"code": "000000"})
    code, body = get("/signup")
    assert "didn" in body

    post("/next", {"code": VALID_CODE})
    code, _ = get("/signup")
    assert code == 303


# --------------------------------------------------------------------------
# 登录（core/verify.py 的契约）
# --------------------------------------------------------------------------
def test_login_success(server):
    _, post = _client(server)
    reg_get, reg_post = _client(server)
    _register(reg_get, reg_post, "loginuser1", "S3cret!aa")

    get, post = _client(server)
    code, body = get("/login")
    assert code == 200 and 'name="identifier"' in body

    post("/login", {"identifier": "loginuser1@gmail.com"})
    code, body = get("/login")
    assert 'type="password"' in body
    assert 'name="Passwd"' in body

    status = post("/login", {"Passwd": "S3cret!aa"})
    assert status == 303

    code, body = get("/myaccount")
    assert "loginuser1@gmail.com" in body


def test_login_wrong_password(server):
    reg_get, reg_post = _client(server)
    _register(reg_get, reg_post, "loginuser2", "S3cret!aa")

    get, post = _client(server)
    get("/login")
    post("/login", {"identifier": "loginuser2@gmail.com"})
    get("/login")
    post("/login", {"Passwd": "wrong-one"})

    code, body = get("/login")
    assert "Wrong password" in body
    assert 'type="password"' in body        # 停在密码页


def test_login_unknown_account(server):
    get, post = _client(server)
    get("/login")
    post("/login", {"identifier": "nobody-here@gmail.com"})
    # 现代 Google 会先让你输密码，再在密码阶段报"账号不存在"，这里照做
    get("/login")
    post("/login", {"Passwd": "whatever"})

    code, body = get("/login")
    assert "Couldn't find your Google Account" in body
    assert 'name="identifier"' in body      # 退回账号输入页
