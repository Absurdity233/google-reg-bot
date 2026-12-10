"""登录状态分类：优先级、多语言、边界。"""

from __future__ import annotations

import pytest

from core.login_status import (
    STATUS_BAD_PASSWORD,
    STATUS_BLOCKED,
    STATUS_CAPTCHA,
    STATUS_DISABLED,
    STATUS_ERROR,
    STATUS_NEEDS_VERIFY,
    STATUS_NOT_FOUND,
    STATUS_OK,
    classify_login,
)

MYACCOUNT = "https://myaccount.google.com/?hl=en"


@pytest.mark.parametrize("url,body,expect", [
    (MYACCOUNT, "", STATUS_OK),
    ("http://127.0.0.1:8765/myaccount", "Welcome, Wei", STATUS_OK),
    ("https://accounts.google.com/signin/v2/challenge/pwd", "", STATUS_NEEDS_VERIFY),
    ("https://accounts.google.com/signin/v2/identifier",
     "Couldn't find your Google Account", STATUS_NOT_FOUND),
    ("https://accounts.google.com/signin/v2/challenge/pwd",
     "Wrong password. Try again.", STATUS_BAD_PASSWORD),
    ("https://accounts.google.com/signin/v2/challenge/pwd",
     "Your account has been disabled", STATUS_DISABLED),
    ("https://accounts.google.com/signin/v2/identifier",
     "We detected unusual activity", STATUS_BLOCKED),
    ("https://accounts.google.com/signin/v2/challenge/pwd",
     "Verify it's you", STATUS_NEEDS_VERIFY),
    ("https://accounts.google.com/signin/v2/identifier",
     "Please tick the reCAPTCHA box", STATUS_CAPTCHA),
    ("https://accounts.google.com/signin/v2/identifier", "", STATUS_ERROR),
])
def test_classify(url, body, expect):
    assert classify_login(url, body) == expect


def test_bad_password_wins_over_needs_verify():
    """
    Google 会在密码错误页同时渲染 "Verify it's you" 入口。
    如果先匹配 needs_verify，密码错就会被误报成风控 —— 这类误判会让人去换代理，
    而真正该做的是核对密码。
    """
    body = "Wrong password. Try again. Or verify it's you"
    assert classify_login("https://accounts.google.com/signin", body) == STATUS_BAD_PASSWORD


def test_chinese_and_japanese_messages():
    assert classify_login("https://accounts.google.com/x", "找不到您的 Google 账号") == STATUS_NOT_FOUND
    assert classify_login("https://accounts.google.com/x", "密码错误") == STATUS_BAD_PASSWORD
    assert classify_login("https://accounts.google.com/x", "已阻止您登录") == STATUS_BLOCKED


def test_enter_password_counts_as_bad_password():
    # 提交后仍停在密码页 = 密码没被接受
    assert classify_login("https://accounts.google.com/signin/v2/challenge/pwd",
                          "Enter your password") == STATUS_BAD_PASSWORD
