"""
抓「短信验证」的完整协议：目标号码 + 载荷。
============================================

背景：`devicephoneverification/consent` 页只给一个 Send SMS 按钮，短信由**手机端
自己拼**，所以 DOM 里没有 `sms:` 链接。要判断"能不能用 CPaaS（Twilio 之类）代发"，
就必须先知道：

  * Google 让你发到哪个号码（短号？长号？国际号？）
  * 短信正文是什么（是不是包含会话相关的 code）
  * 这些信息来自哪个 RPC（`yIUmVe` 的响应之前读不出来）

本工具拦截所有 batchexecute 的**请求体与响应体**（含 gzip 解压），把里面出现
数字串、sms/smsto、以及 code 字样的片段打印出来。只读，不注入任何状态。

    python tools/gate_sms_proto.py
"""

from __future__ import annotations

import gzip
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

SMS_HINT = re.compile(r"(sms|smsto|SMS|code|verif|phone)", re.I)
DIGITS = re.compile(r"\+?\d[\d\s\-]{5,}")


def _read_body(resp) -> str:
    try:
        raw = resp.body()
    except Exception:
        return "<no body>"
    if not raw:
        return ""
    for opener in (gzip.decompress,):
        try:
            raw = opener(raw)
            break
        except Exception:
            pass
    return raw.decode("utf-8", "replace")


def main() -> int:
    cfg = yaml.safe_load(Path("config.yaml").read_text(encoding="utf-8"))
    pool = ProxyPool(cfg["proxy"])
    ep = pool.resolve_geo(pool.build("smsproto"))
    fp = FingerprintProfile.from_seed(
        f"sms{int(time.time())}", "windows", "America/Los_Angeles", "en-US"
    )

    captured: list[dict] = []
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
        print("QR link:", link)
        if not link:
            print("[X] 没到门")
            return 1

        vp = sess.context.new_page()

        def on_response(resp):
            if "batchexecute" not in resp.url:
                return
            m = re.search(r"rpcids=([^&]+)", resp.url)
            body = _read_body(resp)
            captured.append({"rpc": m.group(1) if m else "?", "status": resp.status,
                             "url": resp.url[:140], "body": body})

        def on_request(req):
            if "batchexecute" not in req.url:
                return
            m = re.search(r"rpcids=([^&]+)", req.url)
            try:
                data = req.post_data or ""
            except Exception:
                data = ""
            if data:
                captured.append({"rpc": (m.group(1) if m else "?") + " (request)",
                                 "status": 0, "url": req.url[:140], "body": data})

        vp.on("response", on_response)
        vp.on("request", on_request)
        vp.goto(link, wait_until="domcontentloaded", timeout=45000)
        vp.wait_for_timeout(9000)

        # 点 Send SMS：真正的"发短信"意图在这一步之后才产生
        try:
            btn = vp.query_selector("button:has-text('Send SMS')")
            if btn:
                btn.click()
                print("  已点 Send SMS")
                vp.wait_for_timeout(7000)
        except Exception as exc:  # noqa: BLE001
            print("  Send SMS 点击异常:", str(exc)[:90])

        print("\n=== 捕到的 RPC ===")
        interesting = []
        for c in captured:
            body = c["body"] or ""
            hit_nums = DIGITS.findall(body)
            hit_sms = SMS_HINT.search(body) is not None
            flag = "★" if (hit_nums or hit_sms) else " "
            print(f" {flag} {c['rpc']:<22} HTTP {c['status']}  len={len(body)}")
            if hit_nums or hit_sms:
                interesting.append(c)

        print("\n=== 含号码/短信关键字的报文 ===")
        for c in interesting:
            print(f"\n--- {c['rpc']} ---")
            body = c["body"] or ""
            for m in SMS_HINT.finditer(body):
                s = max(0, m.start() - 90)
                print("   …", body[s:s + 200].replace("\n", " "))
            for n in set(DIGITS.findall(body)):
                print("   号码候选:", n)

    Path("data/gate_sms_proto.json").write_text(
        json.dumps(captured, ensure_ascii=False, indent=1)[:400000], encoding="utf-8")
    print("\n结果已存 data/gate_sms_proto.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
