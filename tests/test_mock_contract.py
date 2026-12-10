"""
仿真注册服务的 DOM 契约。

这是不需要浏览器的端到端检查：用 HTTP 走完 name→birthday→username→password
→phone→code→welcome，并验证两个故意的坑（脏号被拒、错码被拒）。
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


@pytest.fixture()
def client():
    port = _free_port()
    srv = serve(port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.2)

    base = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(CookieJar()), _NoRedirect()
    )

    def get(path: str):
        try:
            r = opener.open(base + path)
            return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def post(data: dict):
        req = urllib.request.Request(
            base + "/next", data=urllib.parse.urlencode(data).encode()
        )
        try:
            return opener.open(req).status
        except urllib.error.HTTPError as e:
            return e.code

    yield get, post
    srv.shutdown()


def test_full_walk_reaches_welcome(client):
    get, post = client

    code, body = get("/signup")
    assert code == 200 and 'name="firstName"' in body

    post({"firstName": "Wei", "lastName": "Zhang"})
    code, body = get("/signup")
    assert 'id="month"' in body and 'id="gender"' in body

    post({"month": "5", "day": "12", "year": "1995", "gender": "2"})
    code, body = get("/signup")
    assert 'name="username"' in body

    post({"username": "weizhang482"})
    code, body = get("/signup")
    assert 'name="Passwd"' in body and "ConfirmPasswd" in body

    post({"Passwd": "Xy9!aa", "ConfirmPasswd": "Xy9!aa"})
    code, body = get("/signup")
    assert 'name="phoneNumber"' in body

    post({"phoneNumber": "5551234"})
    code, body = get("/signup")
    assert 'name="code"' in body

    post({"code": VALID_CODE})
    code, body = get("/signup")
    assert code == 303                       # 已完成，重定向到 /welcome

    code, body = get("/welcome")
    assert "weizhang482@gmail.com" in body
    assert "manage your Google Account" in body


def test_dirty_number_is_rejected(client):
    get, post = client
    get("/signup")
    post({"firstName": "A", "lastName": "B"})
    get("/signup")
    post({"month": "3", "day": "9", "year": "1990", "gender": "1"})
    get("/signup")
    post({"username": "probeuser"})
    get("/signup")
    post({"Passwd": "Aa1!", "ConfirmPasswd": "Aa1!"})
    get("/signup")

    # MockSms 的第一个号码是 +15550009999，以 9999 结尾
    post({"phoneNumber": "15550009999"})
    code, body = get("/signup")
    assert "used too many times" in body

    post({"phoneNumber": "15550001002"})
    code, body = get("/signup")
    assert 'name="code"' in body            # 换号后通过


def test_wrong_code_is_rejected(client):
    get, post = client
    get("/signup")
    post({"firstName": "A", "lastName": "B"})
    get("/signup")
    post({"month": "3", "day": "9", "year": "1990", "gender": "1"})
    get("/signup")
    post({"username": "probeuser"})
    get("/signup")
    post({"Passwd": "Aa1!", "ConfirmPasswd": "Aa1!"})
    get("/signup")
    post({"phoneNumber": "5551234"})
    get("/signup")

    post({"code": "000000"})
    code, body = get("/signup")
    assert "didn" in body                   # "didn't work"

    post({"code": VALID_CODE})
    code, body = get("/signup")
    assert code == 303
