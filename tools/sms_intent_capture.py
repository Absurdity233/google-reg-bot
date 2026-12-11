"""
抓 Google 验证页触发的 `sms:` 意图（目标号码 + 短信正文）
=======================================================

为什么需要：网页端从头到尾不知道目标号码和短信内容 —— 那是**设备自己拼**的。
所以要判断"某个号源能不能用"，必须先知道要发到哪、发什么。

做法：把 QR 验证链接在**安卓设备**的浏览器里打开，点 Send SMS，
然后从 logcat / UI 树里把 `sms:<number>?body=<code>` 抓出来。

抓到之后：
  * 用 `tools/sim_gateway.py` 让 GSM 模块/短信猫发这条短信
  * 或直接在带 SIM 的手机上让系统发出

    # 自动跑到门拿链接，再在设备上打开并抓意图
    python tools/sms_intent_capture.py --serial emulator-5556

    # 用已经拿到的链接
    python tools/sms_intent_capture.py --link https://g.co/verify/XXXX --serial emulator-5556

输出：目标号码、短信正文（含 code）、以及完整的 intent 行。
"""

from __future__ import annotations

import argparse
import re
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from core.android import ADB, find_node, walk  # noqa: E402

DEFAULT_ADB = r"F:\androidsdk\platform-tools\adb.exe"

# sms: 或 smsto: 开头，可能带 ?body=，也可能 body 被 URL 编码
SMS_URI = re.compile(r"(smsto?:[^\s\"']+)", re.I)
VIEW_LINE = re.compile(r"(dat|act)=.*(sms|SENDTO)", re.I)


def collect(adb: ADB) -> list[str]:
    out = adb.shell("logcat -d 2>/dev/null | grep -iE 'sms|sendto|intent' | tail -n 200")
    return [ln.strip() for ln in (out or "").splitlines() if ln.strip()]


def parse(adb: ADB, lines: list[str]) -> tuple[str, str, str]:
    """从日志行里扒出 (原样 URI, 号码, 正文)"""
    for ln in lines:
        m = SMS_URI.search(ln)
        if not m:
            continue
        uri = m.group(1)
        # 去掉常见的转义与尾部标点
        uri = uri.replace("\\/", "/").rstrip("'\"),")
        num, body = "", ""
        if "?" in uri:
            head, query = uri.split("?", 1)
            num = head.split(":", 1)[1]
            params = urllib.parse.parse_qs(query)
            body = (params.get("body") or params.get("sms_body") or [""])[0]
        else:
            num = uri.split(":", 1)[1]
        return uri, urllib.parse.unquote(num), urllib.parse.unquote(body)
    return "", "", ""


def tap_send_sms(adb: ADB, rounds: int = 8) -> bool:
    """在验证页上找到并点 Send SMS / 继续"""
    words = ("Send SMS", "Send", "Continue", "继续", "发送")
    for _ in range(rounds):
        nodes = adb.ui()
        for w in words:
            n = find_node(nodes, text=w) or find_node(nodes, contains=w)
            if n is not None:
                adb.tap_node(n, nodes)
                print(f"  点了 {w!r}")
                time.sleep(3)
                return True
        time.sleep(2)
    print("  [X] 没找到 Send SMS 按钮")
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serial", default="")
    ap.add_argument("--adb", default=DEFAULT_ADB)
    ap.add_argument("--link", default="", help="已有的 g.co/verify 链接")
    ap.add_argument("--config", default="config.yaml")
    args = ap.parse_args()

    link = args.link
    if not link:
        print("[1/3] 网页端跑一遍注册，取验证链接 …")
        import yaml

        import tools.gate_lab as G

        cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
        for attempt in range(3):
            link = G.fetch_gate_link(cfg)
            if link:
                break
            print(f"  第 {attempt + 1} 次没到门，重试")
        if not link:
            print("[X] 拿不到链接")
            return 1
    print(f"  link = {link}")

    adb = ADB(serial=args.serial, adb_path=args.adb)
    devs = adb.devices()
    print(f"[2/3] 设备: {devs}")
    if not devs:
        print("[X] 没有在线设备")
        return 1

    adb.shell("logcat -c")
    adb.shell(f'am start -a android.intent.action.VIEW -d "{link}"')
    time.sleep(6)

    nodes = adb.ui()
    body = " ".join(n.label for n in walk(nodes) if n.label)
    print("  当前页:", body[:160].replace("\n", " "))
    if "tap to continue" in body.lower():
        for w in ("Continue", "继续"):
            n = find_node(nodes, text=w)
            if n:
                adb.tap_node(n, nodes)
                time.sleep(4)
                break

    print("[3/3] 点 Send SMS 并抓 intent …")
    tap_send_sms(adb)
    time.sleep(4)

    lines = collect(adb)
    uri, num, sbody = parse(adb, lines)
    print()
    if uri:
        print("=== 抓到 sms 意图 ===")
        print("  URI :", uri[:220])
        print("  号码:", num or "(未解析)")
        print("  正文:", sbody or "(未解析)")
        Path("data/sms_intent.txt").write_text(
            f"uri={uri}\nnumber={num}\nbody={sbody}\n", encoding="utf-8")
        print("\n已存 data/sms_intent.txt")
        return 0

    print("=== 没有 sms 意图 ===")
    print("  可能原因：设备没有短信应用 / 无电话功能（模拟器常见），")
    print("  Chrome 在无 SMS handler 时不会派发 sms: intent。")
    print("  相关日志（前 12 行）:")
    for ln in lines[:12]:
        print("   ", ln[:150])
    return 2


if __name__ == "__main__":
    sys.exit(main())
