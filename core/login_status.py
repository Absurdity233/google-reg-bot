"""
登录状态分类（纯函数，无浏览器依赖）。

单独成文件的原因：`core/verify.py` 依赖 playwright，CI 里不装浏览器内核，
分类逻辑必须能被单测直接 import。风控判定规则也值得独立演进。
"""

from __future__ import annotations

import re

STATUS_OK = "ok"
STATUS_BAD_PASSWORD = "bad_password"
STATUS_NOT_FOUND = "not_found"
STATUS_DISABLED = "disabled"
STATUS_NEEDS_VERIFY = "needs_verify"
STATUS_CAPTCHA = "captcha"
STATUS_BLOCKED = "blocked"
STATUS_ERROR = "error"

ALL_STATUSES = (
    STATUS_OK, STATUS_BAD_PASSWORD, STATUS_NOT_FOUND, STATUS_DISABLED,
    STATUS_NEEDS_VERIFY, STATUS_CAPTCHA, STATUS_BLOCKED, STATUS_ERROR,
)

# (正则, 状态) —— 顺序即优先级。
# 先判"明确失败"再判"需要验证"：Google 会在密码错误页同时渲染
# "Verify it's you" 入口，反过来的顺序会把密码错误报成风控。
_RULES: list[tuple[str, str]] = [
    (r"couldn.t find your google account|找不到您的 google 账号|アカウントが見つかりません",
     STATUS_NOT_FOUND),
    (r"account has been disabled|账号已停用|アカウントが無効", STATUS_DISABLED),
    (r"wrong password|密码错误|パスワードが正しくありません", STATUS_BAD_PASSWORD),
    (r"unusual activity|已阻止您登录|异常活动|不審なアクティビティ", STATUS_BLOCKED),
    (r"verify it.s you|验证是您本人|本人であることを確認|2-step verification|两步验证",
     STATUS_NEEDS_VERIFY),
    (r"confirm your recovery|确认您的恢复", STATUS_NEEDS_VERIFY),
]

_CHALLENGE_PATH_HINTS = ("checkpoint", "challenge", "signin/v2/challenge")


def classify_login(url: str, body: str) -> str:
    """
    给 URL 和页面正文，返回状态码。纯函数，可单测。

    判定顺序（踩过一次坑才定下来）：
      1. 已登录 → ok
      2. 正文里的**明确失败文案**优先：密码错、账号不存在、停用、拦截
      3. 仍停在密码页（"Enter your password"）→ bad_password
      4. 验证码 → captcha
      5. 最后才看 URL 里的 challenge/checkpoint → needs_verify

    为什么 URL 判定要放最后：`/signin/v2/challenge/pwd` 这个路径**密码页和
    二次验证页共用**。先按 URL 判会把"密码错"误报成风控 —— 那会让人去换代理，
    而真正该做的是核对密码。
    """
    u = (url or "").lower()
    b = (body or "").lower()

    if "myaccount" in u or "mail.google.com" in u:
        return STATUS_OK

    for pattern, status in _RULES:
        if re.search(pattern, b):
            return status

    if "enter your password" in b or "输入您的密码" in b:
        return STATUS_BAD_PASSWORD
    if "recaptcha" in b or "not a robot" in b:
        return STATUS_CAPTCHA
    if any(h in u for h in _CHALLENGE_PATH_HINTS):
        return STATUS_NEEDS_VERIFY
    return STATUS_ERROR
