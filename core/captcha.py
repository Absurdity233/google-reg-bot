"""
验证码层
========

Google 注册上遇到的是 reCAPTCHA v2/v3（Enterprise），有几种形态：

* **不可见评分**（v3）：没有交互，直接按分数放行/拦截 —— 这种只能靠前置的
  IP + 指纹 + 行为去抬分，代码层没有"解"的动作
* **图片九宫格**（v2 checkbox 后弹出）：用求解器（2captcha 协议）拿 token
* **音频挑战**：点耳机图标 → 下载音频 → 本地 STT（whisper）转文字 → 填答案
  这条路成功率比图片高，且不依赖第三方

策略顺序：先等下自动通过（v3 常常几秒后自己过），再走音频，最后走求解器。
"""

from __future__ import annotations

import io
import re
import time
from dataclasses import dataclass
from typing import Optional

import requests

try:
    from playwright.sync_api import Frame, Page
except ImportError:  # 没有 playwright（CI）时也要能导入本模块
    Frame = object  # type: ignore[assignment,misc]
    Page = object  # type: ignore[assignment,misc]

RECAPTCHA_IFRAME_HINTS = [
    'iframe[src*="recaptcha/api2/anchor"]',
    'iframe[src*="recaptcha/enterprise/anchor"]',
    'iframe[title*="reCAPTCHA"]',
]
RECAPTCHA_BFRAME_HINTS = [
    'iframe[src*="recaptcha/api2/bframe"]',
    'iframe[src*="recaptcha/enterprise/bframe"]',
    'iframe[title*="challenge"]',
]


@dataclass
class CaptchaConfig:
    strategy: str = "audio_or_solver"
    solver_endpoint: str = ""
    solver_key: str = ""
    audio_stt_endpoint: str = ""
    max_attempts: int = 3

    @classmethod
    def from_cfg(cls, cfg: dict) -> "CaptchaConfig":
        return cls(
            strategy=cfg.get("strategy", "audio_or_solver"),
            solver_endpoint=cfg.get("solver_endpoint", ""),
            solver_key=cfg.get("solver_key", ""),
            audio_stt_endpoint=cfg.get("audio_stt_endpoint", ""),
            max_attempts=cfg.get("max_attempts", 3),
        )


class CaptchaSolver:
    def __init__(self, page: Page, cfg: CaptchaConfig, humanizer=None):
        self.page = page
        self.cfg = cfg
        self.h = humanizer

    # ------------------------------------------------------------------
    def captcha_present(self) -> bool:
        for sel in RECAPTCHA_IFRAME_HINTS:
            if self.page.query_selector(sel):
                return True
        # 有些页面是 inline widget
        if self.page.query_selector('div.g-recaptcha, div[data-sitekey]'):
            return True
        return False

    def wait_auto_pass(self, timeout_s: float = 8.0) -> bool:
        """不可见 v3 常在几秒后自动消解；期间只做人类动作，不干预"""
        end = time.time() + timeout_s
        while time.time() < end:
            if not self.captcha_present():
                return True
            if self.h:
                self.h.move_to(
                    __import__("random").randint(300, 900),
                    __import__("random").randint(200, 600),
                    overshoot=False,
                )
            time.sleep(0.8)
        return not self.captcha_present()

    def _anchor_frame(self) -> Optional[Frame]:
        for sel in RECAPTCHA_IFRAME_HINTS:
            el = self.page.query_selector(sel)
            if el:
                fr = el.content_frame()
                if fr:
                    return fr
        return None

    def _bframe(self) -> Optional[Frame]:
        for sel in RECAPTCHA_BFRAME_HINTS:
            el = self.page.query_selector(sel)
            if el:
                fr = el.content_frame()
                if fr:
                    return fr
        return None

    def click_checkbox(self) -> None:
        fr = self._anchor_frame()
        if not fr:
            return
        box = fr.query_selector("#recaptcha-anchor, .recaptcha-checkbox-border")
        if box:
            if self.h:
                self.h.click_element(box)
            else:
                box.click()
            time.sleep(1.5)

    # ------------------------------------------------------------------
    def solve(self) -> bool:
        self.click_checkbox()
        time.sleep(1.2)

        if not self.captcha_present():
            return True
        if self.wait_auto_pass(3.0):
            return True

        for attempt in range(self.cfg.max_attempts):
            strategy = self.cfg.strategy
            if strategy in ("audio", "audio_or_solver"):
                if self._try_audio():
                    return True
            if strategy in ("solver", "audio_or_solver"):
                if self._try_solver():
                    return True
            time.sleep(2.0)
        return False

    # ------------------------------------------------------------------
    def _try_audio(self) -> bool:
        if not self.cfg.audio_stt_endpoint:
            return False
        bf = self._bframe()
        if not bf:
            return False
        try:
            # 切到音频挑战
            btn = bf.query_selector("#recaptcha-audio-button, .rc-button-audio")
            if btn:
                btn.click()
                time.sleep(2.5)
            else:
                return False

            # 下载音频
            src_el = bf.query_selector("#audio-source, audio source, audio")
            if not src_el:
                return False
            src = src_el.get_attribute("src")
            if not src:
                return False

            audio = requests.get(src, timeout=30).content
            text = self._stt(audio)
            if not text:
                return False

            inp = bf.query_selector("#audio-response, input[name='response']")
            if not inp:
                return False
            if self.h:
                self.h.type_text(text.lower(), inp)
            else:
                inp.fill(text.lower())
            time.sleep(0.6)

            verify = bf.query_selector("#recaptcha-verify-button, .rc-button-default")
            if verify:
                verify.click()
                time.sleep(2.5)

            if not self.captcha_present():
                return True
            # 失败的提示
            err = bf.query_selector(".rc-audiochallenge-error-message")
            if err and err.inner_text().strip():
                return False
            return False
        except Exception as exc:
            print(f"  [captcha] audio failed: {exc}")
            return False

    def _stt(self, audio_bytes: bytes) -> Optional[str]:
        try:
            files = {"file": ("challenge.mp3", io.BytesIO(audio_bytes), "audio/mpeg")}
            r = requests.post(self.cfg.audio_stt_endpoint, files=files, timeout=60)
            data = r.json()
            return (data.get("text") or data.get("result") or "").strip()
        except Exception as exc:
            print(f"  [captcha] stt failed: {exc}")
            return None

    # ------------------------------------------------------------------
    def _try_solver(self) -> bool:
        """2captcha 协议：in.php 下单 → res.php 轮询"""
        if not (self.cfg.solver_endpoint and self.cfg.solver_key):
            return False
        sitekey = None
        el = self.page.query_selector("div[data-sitekey]")
        if el:
            sitekey = el.get_attribute("data-sitekey")
        if not sitekey:
            for sel in RECAPTCHA_IFRAME_HINTS:
                m = re.search(r"k=([A-Za-z0-9_-]+)", self.page.query_selector(sel).get_attribute("src") or "")
                if m:
                    sitekey = m.group(1)
                    break
        if not sitekey:
            return False

        try:
            r = requests.post(
                self.cfg.solver_endpoint.rsplit("/", 1)[0] + "/in.php",
                data={
                    "key": self.cfg.solver_key,
                    "method": "userrecaptcha",
                    "googlekey": sitekey,
                    "pageurl": self.page.url,
                    "invisible": 1,
                    "json": 1,
                },
                timeout=30,
            ).json()
            if r.get("status") != 1:
                return False
            task_id = r["request"]
        except Exception as exc:
            print(f"  [captcha] solver submit failed: {exc}")
            return False

        deadline = time.time() + 120
        while time.time() < deadline:
            time.sleep(5)
            try:
                res = requests.get(
                    self.cfg.solver_endpoint.rsplit("/", 1)[0] + "/res.php",
                    params={"key": self.cfg.solver_key, "action": "get", "id": task_id, "json": 1},
                    timeout=20,
                ).json()
            except Exception:
                continue
            if res.get("status") == 1:
                token = res["request"]
                return self._inject_token(token)
        return False

    def _inject_token(self, token: str) -> bool:
        js = """
        (token) => {
          const ta = document.querySelector('textarea[name="g-recaptcha-response"], #g-recaptcha-response');
          if (ta) { ta.style.display='block'; ta.value = token; }
          const hidden = document.querySelectorAll('[name="g-recaptcha-response"]');
          hidden.forEach(h => { h.value = token; });
          // 触发回调
          if (window.___grecaptcha_cfg) {
            try {
              const clients = window.___grecaptcha_cfg.clients || {};
              Object.values(clients).forEach(c => {
                const walk = (o) => {
                  if (!o || typeof o !== 'object') return;
                  for (const k in o) {
                    try {
                      if (o[k] && typeof o[k].callback === 'function') o[k].callback(token);
                    } catch(e) {}
                  }
                };
                walk(c);
              });
            } catch(e) {}
          }
        }
        """
        try:
            self.page.evaluate(js, token)
            time.sleep(1.5)
            return not self.captcha_present()
        except Exception:
            return False
