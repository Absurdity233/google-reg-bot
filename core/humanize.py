"""
行为模拟层
==========

风控的行为模型看的是**分布**，不是单点：
  - 打字间隔是否符合人类分布（不是固定 100ms）
  - 鼠标轨迹是否带曲率与加减速（直线 = 脚本）
  - 聚焦后到开始输入之间的思考停顿
  - 表单字段之间的移动方式（点选 vs Tab）
  - 提交前的最后一次犹豫

这里用三次贝塞尔 + 速度曲线模拟鼠标，用截断正态分布模拟击键间隔，
并保留一个 typo 通道（打错再退格——真实用户几乎必然发生）。
"""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass

try:
    from playwright.sync_api import Page
except ImportError:  # 没有 playwright（CI）时也要能导入本模块
    Page = object  # type: ignore[assignment,misc]


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _trunc_normal(mean: float, sd: float, lo: float, hi: float) -> float:
    for _ in range(8):
        v = random.gauss(mean, sd)
        if lo <= v <= hi:
            return v
    return _clamp(mean, lo, hi)


@dataclass
class BehaviorConfig:
    typing_min_delay_ms: int = 55
    typing_max_delay_ms: int = 210
    typo_rate: float = 0.03
    pre_submit_pause_ms: tuple[int, int] = (900, 2600)
    pre_field_focus_pause_ms: tuple[int, int] = (350, 1100)
    mouse_paths: bool = True
    scroll_before_input: bool = True
    tab_navigation: bool = True

    @classmethod
    def from_cfg(cls, cfg: dict) -> "BehaviorConfig":
        return cls(
            typing_min_delay_ms=cfg.get("typing_min_delay_ms", 55),
            typing_max_delay_ms=cfg.get("typing_max_delay_ms", 210),
            typo_rate=cfg.get("typo_rate", 0.03),
            pre_submit_pause_ms=tuple(cfg.get("pre_submit_pause_ms", [900, 2600])),
            pre_field_focus_pause_ms=tuple(cfg.get("pre_field_focus_pause_ms", [350, 1100])),
            mouse_paths=cfg.get("mouse_paths", True),
            scroll_before_input=cfg.get("scroll_before_input", True),
            tab_navigation=cfg.get("tab_navigation", True),
        )


class Humanizer:
    def __init__(self, page: Page, cfg: BehaviorConfig):
        self.page = page
        self.cfg = cfg
        self._cursor = (random.randint(200, 800), random.randint(200, 500))

    # ------------------------------------------------------------------
    # 鼠标
    # ------------------------------------------------------------------
    def _bezier(self, p0, p1, p2, p3, t: float):
        x = ((1 - t) ** 3 * p0[0] + 3 * (1 - t) ** 2 * t * p1[0]
             + 3 * (1 - t) * t ** 2 * p2[0] + t ** 3 * p3[0])
        y = ((1 - t) ** 3 * p0[1] + 3 * (1 - t) ** 2 * t * p1[1]
             + 3 * (1 - t) * t ** 2 * p2[1] + t ** 3 * p3[1])
        return x, y

    def move_to(self, x: float, y: float, overshoot: bool = True) -> None:
        if not self.cfg.mouse_paths:
            self.page.mouse.move(x, y)
            self._cursor = (x, y)
            return

        sx, sy = self._cursor
        # 控制点偏移：让人手轨迹带弧，而不是直连
        dist = math.hypot(x - sx, y - sy)
        bend = _clamp(dist * random.uniform(0.1, 0.35), 20, 260)
        c1 = (sx + (x - sx) * random.uniform(0.15, 0.35) + random.uniform(-bend, bend),
              sy + (y - sy) * random.uniform(0.15, 0.35) + random.uniform(-bend, bend))
        c2 = (sx + (x - sx) * random.uniform(0.6, 0.85) + random.uniform(-bend, bend),
              sy + (y - sy) * random.uniform(0.6, 0.85) + random.uniform(-bend, bend))

        steps = int(_clamp(dist / 8, 8, 45))
        # 速度曲线：起步慢 → 中段快 → 收尾减速
        for i in range(1, steps + 1):
            t = i / steps
            eased = t * t * (3 - 2 * t)
            px, py = self._bezier((sx, sy), c1, c2, (x, y), eased)
            self.page.mouse.move(px, py)
            time.sleep(_trunc_normal(0.008, 0.003, 0.003, 0.02))

        # 过冲回弹：真实鼠标停位常有一次微调
        if overshoot and random.random() < 0.55:
            ox = x + random.uniform(-6, 6)
            oy = y + random.uniform(-5, 5)
            self.page.mouse.move(ox, oy)
            time.sleep(_trunc_normal(0.05, 0.02, 0.02, 0.12))
            self.page.mouse.move(x, y)

        self._cursor = (x, y)

    def click_element(self, handle) -> None:
        box = handle.bounding_box()
        if not box:
            handle.click()
            return
        cx = box["x"] + box["width"] * random.uniform(0.35, 0.65)
        cy = box["y"] + box["height"] * random.uniform(0.35, 0.65)
        self.move_to(cx, cy)
        time.sleep(_trunc_normal(0.09, 0.04, 0.03, 0.22))
        self.page.mouse.down()
        time.sleep(_trunc_normal(0.055, 0.02, 0.02, 0.12))
        self.page.mouse.up()

    # ------------------------------------------------------------------
    # 键盘
    # ------------------------------------------------------------------
    def type_text(self, text: str, handle=None) -> None:
        if handle is not None:
            self.click_element(handle)
        lo, hi = self.cfg.pre_field_focus_pause_ms
        time.sleep(random.uniform(lo / 1000, hi / 1000))

        for ch in text:
            if random.random() < self.cfg.typo_rate and ch.isalpha():
                wrong = random.choice("abcdefghijklmnopqrstuvwxyz")
                self.page.keyboard.type(wrong)
                time.sleep(_trunc_normal(0.18, 0.08, 0.06, 0.4))
                self.page.keyboard.press("Backspace")
                time.sleep(_trunc_normal(0.12, 0.05, 0.04, 0.25))

            self.page.keyboard.type(ch)

            # 击键间隔：正态 + 偶发长停顿（思考/看屏幕）
            delay = _trunc_normal(
                (self.cfg.typing_min_delay_ms + self.cfg.typing_max_delay_ms) / 2000.0,
                0.045,
                self.cfg.typing_min_delay_ms / 1000.0,
                self.cfg.typing_max_delay_ms / 1000.0,
            )
            if random.random() < 0.06:
                delay += random.uniform(0.25, 0.9)
            time.sleep(delay)

    def paste_like_type(self, text: str) -> None:
        """长文本（密码/邮箱）用分段输入，避免"瞬间出现整串"的特征"""
        chunk = random.randint(3, 7)
        for i in range(0, len(text), chunk):
            self.page.keyboard.type(text[i:i + chunk])
            time.sleep(_trunc_normal(0.16, 0.06, 0.05, 0.35))

    # ------------------------------------------------------------------
    # 页面动作
    # ------------------------------------------------------------------
    def scroll_around(self, times: int = 0) -> None:
        if not self.cfg.scroll_before_input:
            return
        n = times or random.randint(1, 3)
        for _ in range(n):
            dy = random.randint(60, 220) * random.choice([1, 1, -1])
            self.page.mouse.wheel(0, dy)
            time.sleep(_trunc_normal(0.35, 0.14, 0.12, 0.8))

    def dwell(self, seconds: float | None = None) -> None:
        if seconds is None:
            seconds = _trunc_normal(1.6, 0.7, 0.5, 4.5)
        time.sleep(seconds)

    def pre_submit(self) -> None:
        lo, hi = self.cfg.pre_submit_pause_ms
        time.sleep(random.uniform(lo / 1000, hi / 1000))
        # 提交前轻微移动鼠标，模拟"最后确认"
        x, y = self._cursor
        self.move_to(x + random.uniform(-30, 30), y + random.uniform(-20, 20), overshoot=False)

    # ------------------------------------------------------------------
    def warmup(self, seconds: float = 4.0) -> None:
        """落地后先做几次无意义交互，制造会话活跃度"""
        end = time.time() + seconds
        while time.time() < end:
            action = random.choices(
                ["move", "scroll", "pause"], weights=[5, 2, 3], k=1
            )[0]
            if action == "move":
                self.move_to(
                    random.randint(100, 1200),
                    random.randint(100, 700),
                    overshoot=False,
                )
            elif action == "scroll":
                self.page.mouse.wheel(0, random.randint(-80, 180))
            time.sleep(random.uniform(0.4, 1.4))
