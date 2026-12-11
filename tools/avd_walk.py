"""
AVD 分步驱动器
==============

Android 的账号创建界面是 GMS 里的 **WebView**，devtools 端口没开（release 包），
CDP 进不去；但 uiautomator 的无障碍树**能读到 WebView 渲染出来的文字和按钮**。
所以最稳的驱动方式是：dump 控件树 → 按文本找节点 → 点它的可点祖先。

这个工具把"看一眼 / 点一下 / 等某文案出现 / 截图"做成一条命令，
免得每探一步就写一个临时脚本：

    python tools/avd_walk.py                          # 只 dump 当前屏
    python tools/avd_walk.py --tap "Add account" --tap "Google"
    python tools/avd_walk.py --wait "Create account" --shot data/a.png
    python tools/avd_walk.py --tap "Create account" --wait "First name"

每次操作后都会打印当时的可点文本，方便你对下一步做决定。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass

from core.android import ADB, find_node, walk  # noqa: E402

DEFAULT_ADB = r"F:\androidsdk\platform-tools\adb.exe"


def dump(adb: ADB, limit: int = 40) -> list:
    nodes = adb.ui()
    rows = []
    for n in walk(nodes):
        if n.label or n.cls.endswith("EditText"):
            rows.append(n)
    print(f"  — {len(rows)} 个可读节点 —")
    for n in rows[:limit]:
        mark = "[C] " if n.clickable else "    "
        print(f"   {mark}{(n.label or '<edit>')[:52]:54s} {n.cls.split('.')[-1][:12]:12s} {n.bounds}")
    return nodes


def wait_text(adb: ADB, text: str, timeout: float) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        nodes = adb.ui()
        if find_node(nodes, text=text, contains=text) is not None:
            print(f"  [OK] 出现 {text!r}")
            return True
        time.sleep(1.5)
    print(f"  [X] 等 {text!r} 超时 {timeout}s")
    return False


def tap_text(adb: ADB, text: str, timeout: float = 20.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        nodes = adb.ui()
        n = find_node(nodes, text=text) or find_node(nodes, contains=text)
        if n is not None:
            adb.tap_node(n, nodes)
            print(f"  [OK] 点了 {n.label[:40]!r} @ {n.center}")
            time.sleep(1.5)
            return True
        time.sleep(1.5)
    print(f"  [X] 找不到 {text!r}")
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serial", default="emulator-5556")
    ap.add_argument("--adb", default=DEFAULT_ADB)
    ap.add_argument("--tap", action="append", default=[], help="按文本点击，可重复")
    ap.add_argument("--wait", action="append", default=[], help="等文本出现，可重复")
    ap.add_argument("--shot", default="", help="截图到指定路径")
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--timeout", type=float, default=30.0)
    args = ap.parse_args()

    adb = ADB(serial=args.serial, adb_path=args.adb)

    for w in args.wait:
        if not wait_text(adb, w, args.timeout):
            dump(adb, args.limit)
            return 1

    for t in args.tap:
        if not tap_text(adb, t, args.timeout):
            dump(adb, args.limit)
            return 1

    if args.shot:
        ok = adb.screenshot(args.shot)
        print(f"  screenshot {args.shot}: {'ok' if ok else 'failed'}")

    dump(adb, args.limit)
    return 0


if __name__ == "__main__":
    sys.exit(main())
