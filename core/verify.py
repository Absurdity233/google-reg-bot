"""
账号存活校验
============

注册成功只说明"当时拿到号了"，不说明这个号明天还活着。Google 对新号的处置是
延迟的：批量注册后 24–72 小时内可能被要求补手机号、被限制登录、或直接停用。

所以批量跑完必须有一道**登录校验**，把每个账号的真实状态回写进库：

    ok            正常可用
    bad_password  密码错（注册时改过/被强制重置）
    not_found     账号不存在（注册实际上没成功，或被删）
    disabled      已停用
    needs_verify  要求二次验证（设备/手机），通常等于"被风控盯上"
    captcha       登录被验证码拦住
    blocked       命中 "unusual activity" 拦截

分类逻辑抽成纯函数 `classify_login(url, body)`，不依赖浏览器，可以直接单测。
浏览器部分只负责把状态推到密码页、然后读结果。
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass
from typing import Callable

try:
    from playwright.sync_api import Page
    from playwright.sync_api import TimeoutError as PWTimeout
except ImportError:  # 没有 playwright（CI）时也要能导入本模块
    Page = object  # type: ignore[assignment,misc]

    class PWTimeout(Exception):  # type: ignore[no-redef]
        """占位：没有 playwright 就不会有页面，也就不会抛它。"""

from .humanize import Humanizer
from .login_status import (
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

LOGIN_URL = "https://accounts.google.com/ServiceLogin?hl=en&flowName=GlifWebSignIn"

NEXT_WORDS = [
    "Next", "下一步", "次へ", "Weiter", "Suivant", "Siguiente", "Avanti",
    "Volgende", "Nästa", "다음", "继续", "Continue", "Далее",
]

CONSENT_WORDS = [
    "Accept all", "全部接受", "Alle akzeptieren", "Tout accepter",
    "Aceptar todo", "Accetta tutto", "I agree", "同意",
]

__all__ = [
    "AccountVerifier", "VerifyResult", "verify_account", "classify_login",
    "STATUS_OK", "STATUS_BAD_PASSWORD", "STATUS_NOT_FOUND", "STATUS_DISABLED",
    "STATUS_NEEDS_VERIFY", "STATUS_CAPTCHA", "STATUS_BLOCKED", "STATUS_ERROR",
]


@dataclass
class VerifyResult:
    status: str
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK


class AccountVerifier:
    def __init__(self, page: Page, humanizer: Humanizer, log: Callable[[str], None] = print,
                 login_url: str = LOGIN_URL):
        self.page = page
        self.h = humanizer
        self.log = log
        self.login_url = login_url

    # ------------------------------------------------------------------
    def run(self, email: str, password: str) -> VerifyResult:
        try:
            self.page.goto(self.login_url, wait_until="domcontentloaded", timeout=45000)
        except PWTimeout:
            return VerifyResult(STATUS_ERROR, "login page timeout")
        except Exception as exc:
            return VerifyResult(STATUS_ERROR, str(exc)[:100])

        try:
            self.page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        self.h.warmup(random.uniform(1.5, 3.0))
        self._dismiss_consent()

        try:
            if self._already_logged_in():
                return VerifyResult(STATUS_OK, "session already authenticated")

            if not self._enter_email(email):
                return self._finish_from_page("no identifier field")

            time.sleep(random.uniform(0.8, 1.6))
            if not self._enter_password(password):
                # 没到密码页：可能账号不存在、被拦、或被要求先验证
                return self._finish_from_page("no password field")

            return self._finish_from_page("after submit")
        except Exception as exc:
            return VerifyResult(STATUS_ERROR, f"{exc.__class__.__name__}: {str(exc)[:90]}")

    # ------------------------------------------------------------------
    def _body(self) -> str:
        try:
            return self.page.inner_text("body") or ""
        except Exception:
            return ""

    def _finish_from_page(self, detail: str) -> VerifyResult:
        time.sleep(random.uniform(1.2, 2.4))
        status = classify_login(self.page.url, self._body())
        self.log(f"    verify → {status}")
        return VerifyResult(status, detail)

    def _already_logged_in(self) -> bool:
        return "myaccount" in (self.page.url or "").lower()

    def _dismiss_consent(self) -> None:
        for w in CONSENT_WORDS:
            try:
                loc = self.page.get_by_role("button", name=w, exact=False)
                if loc.count() > 0 and loc.first.is_visible():
                    loc.first.click(timeout=3000)
                    time.sleep(0.8)
                    return
            except Exception:
                continue

    # ------------------------------------------------------------------
    def _type_into(self, selectors: list[str], value: str) -> bool:
        """与注册器同款：填入后回读，SPA 水合会清空值"""
        for sel in selectors:
            el = self.page.query_selector(sel)
            if not el or not el.is_visible():
                continue
            for _ in range(3):
                try:
                    el.click()
                    self.page.keyboard.press("Control+A")
                    self.page.keyboard.press("Delete")
                    self.h.type_text(value)
                except Exception:
                    pass
                try:
                    got = (el.input_value() or "").strip()
                except Exception:
                    got = value
                if got == value.strip():
                    return True
                time.sleep(0.4)
        return False

    def _click_next(self) -> bool:
        time.sleep(0.5)
        try:
            self.page.keyboard.press("Escape")     # 关掉自动补全下拉
        except Exception:
            pass
        for w in NEXT_WORDS:
            try:
                loc = self.page.get_by_role("button", name=w, exact=False)
                if loc.count() > 0 and loc.first.is_visible():
                    loc.first.click(timeout=5000)
                    return True
            except Exception:
                continue
        return False

    def _enter_email(self, email: str) -> bool:
        ok = self._type_into(
            ['input[name="identifier"]', "#identifierId", 'input[type="email"]'], email
        )
        if ok:
            self._click_next()
        return ok

    def _enter_password(self, password: str) -> bool:
        ok = self._type_into(
            ['input[name="Passwd"]', 'input[type="password"]', "#password"], password
        )
        if ok:
            self._click_next()
        return ok


def verify_account(page: Page, humanizer: Humanizer, email: str, password: str,
                   log: Callable[[str], None] = print) -> VerifyResult:
    return AccountVerifier(page, humanizer, log).run(email, password)
