"""
验证门实验室
============

把 Google 注册的 crossflow 验证链接，用不同的**设备身份**分别打开，看每一种
落点和页面给的选项。目的是找出"哪一种身份能拿到可自动化的验证方式"。

背景（社区实测，2026-12）：
  * 桌面 Chrome        → QR「Scan the QR code with your phone」
  * Pixel 7 移动模拟   → `/crossflowverification/samedevice`「Do a device check」
  * iPad UA + 降级 RPC → 曾能拿到 `/uplevelingstep/selection` 里的
                        「Text message (SMS)」单选（6 位 G-xxxxxx 验证码，接码可用）
                        但 2026-12-09 起 Google 让 `MypxBd` 返回 400

本工具只做**只读探测**：打开链接、记录 URL 与页面文案，不注入任何请求。
用它可以判断"某个 UA 现在还能不能看到验证方式选择页"。

    python tools/gate_lab.py                # 默认整套 UA 矩阵
    python tools/gate_lab.py --ua ipad
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass

import yaml  # noqa: E402  # noqa: E402

import tools.selector_probe as P  # noqa: E402
from core.browser import BrowserFactory  # noqa: E402
from core.fingerprint import FingerprintProfile  # noqa: E402
from core.flow_signals import extract_verify_link  # noqa: E402
from core.proxy import ProxyPool, parse_proxy_url  # noqa: E402

# 设备身份矩阵。UA 都取自真实浏览器，`Mobile/15E148` 是那个降级方案里的关键片段
UAS: dict[str, dict] = {
    "chrome-desktop": {
        "ua": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"),
        "viewport": {"width": 1440, "height": 900},
        "is_mobile": False, "has_touch": False,
    },
    "ipad": {
        "ua": ("Mozilla/5.0 (iPad; CPU OS 17_5 like Mac OS X) "
               "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 "
               "Mobile/15E148 Safari/604.1"),
        "viewport": {"width": 820, "height": 1180},
        "is_mobile": True, "has_touch": True,
    },
    "iphone": {
        "ua": ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
               "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 "
               "Mobile/15E148 Safari/604.1"),
        "viewport": {"width": 393, "height": 852},
        "is_mobile": True, "has_touch": True,
    },
    "android-chrome": {
        "ua": ("Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/151.0.0.0 Mobile Safari/537.36"),
        "viewport": {"width": 412, "height": 839},
        "is_mobile": True, "has_touch": True,
    },
    "android-firefox": {
        "ua": ("Mozilla/5.0 (Android 14; Mobile; rv:128.0) "
               "Gecko/128.0 Firefox/128.0"),
        "viewport": {"width": 412, "height": 839},
        "is_mobile": True, "has_touch": True,
    },
}


def fetch_gate_link(cfg: dict) -> str:
    """走一遍注册流程，拿到 crossflow 的验证链接"""
    pool = ProxyPool(cfg["proxy"])
    ep = pool.resolve_geo(pool.build("gatelab"))
    fp = FingerprintProfile.from_seed(
        f"gatelab-{int(time.time())}", "windows", "America/Los_Angeles", "en-US"
    )
    factory = BrowserFactory(cfg, headless=True)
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
        return link


def probe_ua(link: str, name: str, spec: dict, proxy_cfg) -> dict:
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    out: dict = {"ua": name, "url": "", "body": "", "controls": [], "ok": False}
    try:
        browser = pw.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        ctx = browser.new_context(
            user_agent=spec["ua"],
            viewport=spec["viewport"],
            is_mobile=spec["is_mobile"],
            has_touch=spec["has_touch"],
            locale="en-US",
            proxy=proxy_cfg,
        )
        page = ctx.new_page()
        page.goto(link, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3500)

        # 移动 UA 会先落到 `accounts.google.com/shorturl` 的
        # "Tap to continue to the URL you entered" 中转页，
        # 必须点掉 Continue 才能看到真正的落点。
        for _ in range(3):
            body_txt = page.inner_text("body") if page.query_selector("body") else ""
            if "tap to continue" not in body_txt.lower():
                break
            clicked = False
            for sel in ('[aria-label="Continue"]', 'a[aria-label="Continue"]', "text=Continue"):
                try:
                    el = page.query_selector(sel)
                    if el and el.is_visible():
                        el.click()
                        clicked = True
                        break
                except Exception:
                    continue
            if not clicked:
                try:
                    page.get_by_role("button", name="Continue").first.click()
                    clicked = True
                except Exception:
                    pass
            page.wait_for_timeout(3500)
            if not clicked:
                break

        page.wait_for_timeout(2500)
        out["url"] = page.url.split("?")[0]
        info = page.evaluate(
            """() => ({
                body: (document.body.innerText || '').replace(/\\s+/g, ' ').slice(0, 420),
                ctrls: [...document.querySelectorAll('button, a[role=button], [role=radio], input')]
                        .map(e => ({ tag: e.tagName, type: e.type || '',
                                     txt: (e.innerText || e.value || '').trim().slice(0, 40),
                                     aria: e.getAttribute('aria-label') || '' }))
                        .filter(x => x.txt || x.aria).slice(0, 12),
                sms: [...document.querySelectorAll('a[href^="sms:"]')].map(a => a.getAttribute('href')),
            })"""
        )
        out["body"] = info["body"]
        out["controls"] = info["ctrls"]
        out["sms"] = info.get("sms", [])
        out["ok"] = True
        ctx.close()
        browser.close()
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)[:200]
    finally:
        pw.stop()
    return out


def classify(body: str, url: str) -> str:
    low = (body or "").lower()
    u = (url or "").lower()
    if "uplevelingstep/selection" in u or "text message" in low and "voice" in low:
        return "★ 验证方式选择页（SMS 可用！）"
    if "open an sms message with a code you need to send" in low:
        return "outbound SMS（要真 SIM）"
    if "scan the qr code" in low:
        return "QR 跨设备"
    if "do a device check" in low or "samedevice" in u:
        return "同设备设备检查"
    if "enter the code" in low or "enter the 6" in low:
        return "inbound 验证码（接码可用！）"
    return "未知"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--ua", default="", help="只测一个身份")
    ap.add_argument("--out", default="data/gate_lab.json")
    args = ap.parse_args()

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    print("[1/2] 取验证链接 …")
    link = fetch_gate_link(cfg)
    if not link:
        print("[X] 没拿到验证链接")
        return 1
    print(f"  link = {link}")

    proxy_cfg = None
    gw = (cfg.get("proxy") or {}).get("gateway", "")
    if gw:
        parsed = parse_proxy_url(gw)
        if parsed:
            proxy_cfg = {"server": parsed["server"]}
            if parsed.get("username"):
                proxy_cfg["username"] = parsed["username"]
                proxy_cfg["password"] = parsed.get("password", "")

    names = [args.ua] if args.ua else list(UAS)
    results = []
    print(f"[2/2] UA 矩阵：{names}")
    for name in names:
        spec = UAS.get(name)
        if spec is None:
            print(f"  [X] 未知身份 {name}")
            continue
        r = probe_ua(link, name, spec, proxy_cfg)
        verdict = classify(r.get("body", ""), r.get("url", ""))
        r["verdict"] = verdict
        results.append(r)
        print(f"  {name:16s} -> {r.get('url', r.get('error', '?'))}")
        print(f"  {'':16s}    {verdict}")
        if r.get("body"):
            print(f"  {'':16s}    {r['body'][:150]}")

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(
        json.dumps({"link": link, "results": results}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    print(f"\n结果已存 {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
