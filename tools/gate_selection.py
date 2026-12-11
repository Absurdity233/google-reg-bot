"""
最后一块拼图：能不能绕过 QR，直接拿到「选择验证方式」页？
=========================================================

社区（havenicec / Dgkncn）2025 年底的做法是：
  1. 从 QR 拿到 `devicephoneverification/begin?...&tl=xxx`
  2. 注入降级状态 `[3,null,4]`（走 `MypxBd` RPC）
  3. 用 iPad UA 跳到 `/uplevelingstep/selection?TL=<tl>&idv_xdevice=1`
  4. 那一页给「Text message (SMS)」单选 → 填接码号 → 收 6 位 `G-xxxxxx`

2026-12 起社区报告第 2 步被服务端封了（`MypxBd` 400）。

本工具测的是**第 3 步能不能单独成立**：即不注入任何状态，只拿真实的 `tl`
直接访问 selection 页，看 Google 是否仍然给出验证方式选择。

* 如果出现 SMS/语音选择 → 接码平台可用 → **批量注册重新成立**
* 如果打回 consent/QR → 确认必须注入状态，而注入已被封 → 此路不通

结果写到 data/gate_selection.json，便于对比后续版本。
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import yaml  # noqa: E402

import tools.selector_probe as P  # noqa: E402
from core.browser import BrowserFactory  # noqa: E402
from core.fingerprint import FingerprintProfile  # noqa: E402
from core.flow_signals import extract_verify_link  # noqa: E402
from core.proxy import ProxyPool  # noqa: E402

TL_RE = re.compile(r"[?&]tl=([A-Za-z0-9_\-]+)")

DUMP_JS = """() => ({
    url: location.href.split('?')[0],
    body: (document.body.innerText || '').replace(/\\s+/g, ' ').slice(0, 460),
    controls: [...document.querySelectorAll('button,[role=radio],input,a[role=button],[role=button]')]
        .map(e => ({tag: e.tagName, type: e.type || '',
                    txt: (e.innerText || e.value || '').trim().slice(0, 44),
                    aria: e.getAttribute('aria-label') || ''}))
        .filter(x => x.txt || x.aria).slice(0, 14),
})"""


def verdict(url: str, body: str, controls: list) -> str:
    low = (body or "").lower()
    if "uplevelingstep/selection" in url:
        return "★★ 验证方式选择页（SMS 可接码 → 批量成立）"
    if any("text message" in (c.get("txt", "") or "").lower() for c in controls) or "voice call" in low:
        return "★ 出现短信/语音选项"
    if "open an sms message with a code you need to send" in low:
        return "仍要出站短信（需真实 SIM）"
    if "scan the qr code" in low:
        return "打回 QR"
    if "couldn't complete" in low or "could not" in low:
        return "验证失败页"
    return "未知"


def main() -> int:
    cfg = yaml.safe_load(Path("config.yaml").read_text(encoding="utf-8"))
    pool = ProxyPool(cfg["proxy"])
    ep = pool.resolve_geo(pool.build("selection"))
    fp = FingerprintProfile.from_seed(
        f"sel-{int(time.time())}", "windows", "America/Los_Angeles", "en-US"
    )

    factory = BrowserFactory(cfg, headless=True)
    report: dict = {"steps": []}

    with factory.launch(fp, ep, engine="camoufox") as sess:
        page = sess.page
        page.goto(
            "https://accounts.google.com/signup/v2/createaccount"
            "?flowName=GlifWebSignIn&flowEntry=SignUp&hl=en",
            wait_until="domcontentloaded", timeout=45000,
        )
        page.wait_for_timeout(3500)
        P.wait_ready(page)
        for step in ("name", "birthday", "username", "password"):
            P.fill_step(page, step)
            P.click_next(page)
            nxt = P.wait_step_change(page, step)
            print(f"  {step} -> {nxt}")
            if nxt not in ("name", "birthday", "username", "password"):
                break

        link = extract_verify_link(page.inner_text("body") or "")
        print("QR link:", link)
        if not link:
            print("[X] 没到门")
            return 1

        # 同一个 context = 同一份 cookie，tl 才有效
        vp = sess.context.new_page()
        vp.goto(link, wait_until="domcontentloaded", timeout=45000)
        vp.wait_for_timeout(4000)
        print("landed:", vp.url.split("?")[0])

        tl = ""
        for _ in range(3):
            m = TL_RE.search(vp.url)
            if m:
                tl = m.group(1)
                break
            vp.wait_for_timeout(1500)
        print("tl:", (tl[:24] + "…") if tl else "(未取到)")
        report["tl"] = tl
        report["consent_url"] = vp.url[:180]

        if not tl:
            print("[X] 拿不到 tl，无法构造 selection URL")
            Path("data/gate_selection.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
            return 1

        targets = {
            "selection-idv": ("https://accounts.google.com/uplevelingstep/selection"
                              f"?TL={tl}&authuser=0&flowName=GlifWebSignIn&sarp=1&scc=1&idv_xdevice=1"),
            "selection-plain": ("https://accounts.google.com/uplevelingstep/selection"
                                f"?TL={tl}&authuser=0&flowName=GlifWebSignIn"),
        }

        for name, url in targets.items():
            print(f"\n>>> {name}")
            vp.goto(url, wait_until="domcontentloaded", timeout=45000)
            vp.wait_for_timeout(5000)
            info = vp.evaluate(DUMP_JS)
            v = verdict(info["url"], info["body"], info["controls"])
            print(f"    url : {info['url'][:110]}")
            print(f"    结论: {v}")
            print(f"    body: {info['body'][:190]}")
            report["steps"].append({"name": name, "url": info["url"], "verdict": v,
                                    "body": info["body"], "controls": info["controls"]})

    Path("data/gate_selection.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n结果已存 data/gate_selection.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
