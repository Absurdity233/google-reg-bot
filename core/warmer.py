"""
Profile 预热（历史层）
=====================

风控四组信号里，"历史"是最容易被忽略、但批量注册里权重很高的一组：

  一个新 profile 打开浏览器、直接跳到 accounts.google.com/signup ——
  没有 cookie、没有站点数据、localStorage 是空的、Profile 创建时间是 0 秒前。
  这在真实流量里几乎不存在。

所以每个 profile 在第一次注册前先"养"一下：
  访问几个常见站点，产生 cookies / localStorage / IndexedDB，
  停留时间符合人类阅读（不是打开就关），并且**跨多次会话累积**。

预热状态写在 profile 目录下的 `warm.json`：
    {"sessions": 3, "first_warm": 1733..., "last_warm": 1733..., "sites": [...]}

`min_warm_sessions` 控制注册前至少预热几次。批量跑时建议 2–3：
太多浪费时间，太少没有效果。
"""

from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:  # 只有类型检查时才需要 playwright
    from playwright.sync_api import Page

from .humanize import Humanizer

# 按 locale 选常见的本地站点；用真实高流量站，不要用随机小站
SITE_POOL = {
    "en": [
        ("https://www.google.com/search?q=weather+today", (3, 7)),
        ("https://en.wikipedia.org/wiki/Special:Random", (8, 22)),
        ("https://www.youtube.com/", (6, 15)),
        ("https://www.bbc.com/news", (5, 12)),
        ("https://www.reddit.com/r/popular/", (5, 12)),
    ],
    "ja": [
        ("https://www.google.co.jp/search?q=天気", (3, 7)),
        ("https://ja.wikipedia.org/wiki/Special:Random", (8, 22)),
        ("https://www.youtube.com/", (6, 15)),
        ("https://news.yahoo.co.jp/", (5, 12)),
    ],
    "de": [
        ("https://www.google.de/search?q=wetter+heute", (3, 7)),
        ("https://de.wikipedia.org/wiki/Special:Random", (8, 22)),
        ("https://www.youtube.com/", (6, 15)),
        ("https://www.spiegel.de/", (5, 12)),
    ],
    "fr": [
        ("https://www.google.fr/search?q=m%C3%A9t%C3%A9o", (3, 7)),
        ("https://fr.wikipedia.org/wiki/Special:Random", (8, 22)),
        ("https://www.youtube.com/", (6, 15)),
        ("https://www.lemonde.fr/", (5, 12)),
    ],
    "es": [
        ("https://www.google.es/search?q=tiempo+hoy", (3, 7)),
        ("https://es.wikipedia.org/wiki/Special:Random", (8, 22)),
        ("https://www.youtube.com/", (6, 15)),
    ],
    "pt": [
        ("https://www.google.com.br/search?q=previs%C3%A3o+do+tempo", (3, 7)),
        ("https://pt.wikipedia.org/wiki/Special:Random", (8, 22)),
        ("https://www.youtube.com/", (6, 15)),
    ],
    "ko": [
        ("https://www.google.co.kr/search?q=날씨", (3, 7)),
        ("https://ko.wikipedia.org/wiki/Special:Random", (8, 22)),
        ("https://www.youtube.com/", (6, 15)),
    ],
    "zh": [
        ("https://www.google.com/search?q=天气", (3, 7)),
        ("https://zh.wikipedia.org/wiki/Special:Random", (8, 22)),
        ("https://www.youtube.com/", (6, 15)),
    ],
    "id": [
        ("https://www.google.co.id/search?q=cuaca", (3, 7)),
        ("https://id.wikipedia.org/wiki/Special:Random", (8, 22)),
        ("https://www.youtube.com/", (6, 15)),
    ],
}


@dataclass
class WarmState:
    sessions: int = 0
    first_warm: float = 0.0
    last_warm: float = 0.0
    sites: list[str] = None  # type: ignore

    def __post_init__(self):
        if self.sites is None:
            self.sites = []


def _state_path(profile_dir: Path) -> Path:
    return profile_dir / "warm.json"


def load_state(profile_dir: Path) -> WarmState:
    p = _state_path(profile_dir)
    if not p.exists():
        return WarmState()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return WarmState(
            sessions=int(raw.get("sessions", 0)),
            first_warm=float(raw.get("first_warm", 0)),
            last_warm=float(raw.get("last_warm", 0)),
            sites=list(raw.get("sites", [])),
        )
    except Exception:
        return WarmState()


def save_state(profile_dir: Path, st: WarmState) -> None:
    _state_path(profile_dir).write_text(
        json.dumps(st.__dict__, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def needs_warm(profile_dir: Path, min_sessions: int) -> bool:
    st = load_state(profile_dir)
    return st.sessions < min_sessions


def warm(
    page: Page,
    h: Humanizer,
    profile_dir: Path,
    locale: str = "en-US",
    minutes: float = 2.0,
    log: Callable[[str], None] = print,
) -> WarmState:
    """一次预热会话：随机挑 2–4 个站点，按人类节奏停留与滚动"""
    base = locale.split("-")[0]
    pool = SITE_POOL.get(base, SITE_POOL["en"])
    picks = random.sample(pool, k=min(len(pool), random.randint(2, 4)))

    deadline = time.time() + minutes * 60
    st = load_state(profile_dir)
    if st.first_warm == 0:
        st.first_warm = time.time()

    visited: list[str] = []
    for url, (lo, hi) in picks:
        if time.time() > deadline:
            break
        try:
            log(f"    warm → {url[:70]}")
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            h.warmup(random.uniform(1.5, 3.5))

            # 阅读：滚动 + 停留，不是打开就关
            dwell = random.uniform(lo, hi)
            end = time.time() + dwell
            while time.time() < end:
                if random.random() < 0.6:
                    page.mouse.wheel(0, random.randint(80, 400))
                time.sleep(random.uniform(0.8, 2.2))
            visited.append(url)
        except Exception as exc:
            # 用类名判断而不 import playwright：TimeoutError 是内置类型，
            # PWTimeout 是它的子类别名。这样没装 playwright 的环境（CI）也能跑。
            name = exc.__class__.__name__
            if isinstance(exc, TimeoutError) or name == "TimeoutError":
                log("    warm ! timeout, skip")
            else:
                log(f"    warm ! {name}, skip")
            continue

        # 站点之间偶尔"离开"（切到 about:blank 再回来），模拟多标签习惯
        if random.random() < 0.25:
            try:
                page.goto("about:blank", timeout=10000)
                time.sleep(random.uniform(0.5, 1.5))
            except Exception:
                pass

    st.sessions += 1
    st.last_warm = time.time()
    st.sites = (st.sites + visited)[-20:]
    save_state(profile_dir, st)
    log(f"    warm done: sessions={st.sessions} visited={len(visited)}")
    return st
